"""Bounded LangGraph council orchestrator driving RunLedger and LLMTransport."""

from __future__ import annotations

import asyncio
import hashlib
import operator
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, TypedDict

# LangGraph runs locally. Never enable the optional hosted tracing integrations.
os.environ["LANGSMITH_TRACING"] = "false"
os.environ["LANGCHAIN_TRACING_V2"] = "false"
os.environ["LANGCHAIN_TRACING"] = "false"

from langgraph.graph import END, START, StateGraph
from langsmith import tracing_context

from .config import (
    DEFAULT_CONFIGURATION,
    ConfigurationError,
    backend_of,
    configuration_models,
    uses_amp,
    validate_configuration,
)
from .ledger import RunLedger, _local_file
from .prompts import (
    INTAKE_QUESTION_LIMITS,
    LEVEL_WORDS,
    ROUNDS,
    RULES,
    advocate_prompt,
    analyst_prompt,
    coordinator_prompt,
    explainer_prompt,
    follow_up_prompt,
    intake_clarifications,
    intake_prompt,
)
from .report_json import write_json_report
from .report_md import write_report
from .transports.base import LLMTransport, TransportRequest
from .validation import (
    MAX_EXPLAINER,
    MAX_FOLLOW_UP_QUESTION,
    MAX_FOLLOW_UPS,
    _objects,
    _text,
    check_disagreements,
    check_explainer,
    check_intake,
    check_objection_responses,
    check_objections,
    check_reply,
    named_responses,
    parse_reply,
    peer_view,
    recommended_level,
    validate_intake_answers,
)
from .workspace import current_origin


class CouncilGraphState(TypedDict):
    iteration: int
    previous: dict
    feedback: list[str]
    analyses: Annotated[dict, operator.or_]
    failures: Annotated[dict, operator.or_]


class CouncilBlockedError(RuntimeError):
    """A council call failed; the message is safe to display."""


def planned_calls(configuration: dict, level: str) -> int:
    """Model calls a run still makes once its reasoning level is settled."""
    return (
        4 * ROUNDS[level]
        + ("advocate" in configuration and ROUNDS[level] > 1)
        + ("explainer" in configuration)
    )


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _resolve_origin(configuration: dict, manifest: dict) -> str:
    if uses_amp(configuration):
        origin = current_origin()
        if not origin or (manifest.get("amp_url") and manifest["amp_url"] != origin):
            raise ConfigurationError(
                "Run Amp origin is missing or different; select the original workspace or start a new run"
            )
        return origin
    return manifest.get("amp_url", "")


async def run_council(
    run_dir: Path,
    manifest: dict,
    *,
    transport: LLMTransport,
    ask=None,
    choose_level=None,
    follow_up: str | None = None,
    max_iterations: int = 2,
    call_timeout: float = 300,
    total_timeout: float = 1200,
    resume: bool = False,
) -> dict:
    """Run the intake when configured, then the bounded council loop.

    ``ask(questions, assessment)`` supplies one ``{"source": "user", "answer": ...}``,
    ``{"source": "accepted"}`` or ``{"source": "assumed"}`` per intake question.
    It runs before the graph and outside both timeouts: the user may take as
    long as they need, and no model call is in flight while they answer.

    A configuration with ``reasoning`` runs one to three rounds by level, never
    more than ``max_iterations``, the maximum loop count. ``choose_level(level,
    reason, options)`` lets the user replace the intake's recommended level;
    without it the recommendation stands.

    ``follow_up`` asks the coordinator of a finished, resumed run one question
    and returns; it starts no new round.
    """
    configuration = validate_configuration(manifest.get("council_config", DEFAULT_CONFIGURATION))
    origin = _resolve_origin(configuration, manifest)

    leveled = "reasoning" in configuration
    fewest = 1 if leveled else 2
    if not fewest <= max_iterations <= 3 or call_timeout <= 0 or total_timeout <= 0:
        raise ValueError(f"Use {fewest}..3 iterations and positive timeouts")
    allowed = [level for level in ROUNDS if ROUNDS[level] <= max_iterations]
    if leveled and configuration["reasoning"] not in ("auto", *allowed):
        raise ConfigurationError(
            f"Reasoning level {configuration['reasoning']} needs {ROUNDS[configuration['reasoning']]} "
            f"rounds, more than the maximum loop count of {max_iterations}"
        )

    if follow_up is not None:
        if not resume:
            raise ConfigurationError("A follow-up question needs a finished run")
        if (
            not isinstance(follow_up, str)
            or not follow_up.strip()
            or len(follow_up) > MAX_FOLLOW_UP_QUESTION
            or any(ord(char) < 32 and char not in "\t\r\n" for char in follow_up)
        ):
            raise ConfigurationError(
                f"A follow-up question is 1..{MAX_FOLLOW_UP_QUESTION} characters of plain text"
            )
        follow_up = follow_up.strip()

    models = configuration["models"]
    specialists = tuple(role for role in models if role != "coordinator")
    intake = configuration.get("intake")
    if intake and ask is None and follow_up is None:
        raise ConfigurationError("This run has a prompt intake; supply a way to answer its questions")

    # Helper agents keep their own threads and models but are not part of the council's
    # saved model map, which names exactly the three specialists and coordinator.
    helpers = [name for name in ("intake", "advocate", "explainer") if name in configuration]
    call_models = {**models, **{name: configuration[name]["model"] for name in helpers}}
    has_context = bool(manifest["files"])
    if set(manifest["packs"]) != set(specialists):
        raise ConfigurationError("Snapshot packs do not match the configured specialist roles")
    if (
        manifest.get("snapshot_format") != "explicit-text-context-v1"
        or set(manifest["files"]) != set(configuration["context_files"])
    ):
        raise ConfigurationError("Context snapshot does not match the saved configuration")

    # Find a missing key now, not after other models' calls have been paid for.
    check_credentials = getattr(transport, "check_credentials", None)
    if check_credentials is not None:
        needed = [call_models["coordinator"]] if follow_up is not None else call_models.values()
        check_credentials(dict.fromkeys(needed), configuration.get("base_url"))

    ledger = (
        RunLedger.resume(run_dir, manifest, configuration, max_iterations, origin=origin)
        if resume
        else RunLedger.create(run_dir, manifest, configuration, max_iterations, origin=origin)
    )

    with ledger:
        state = ledger.state
        # Per-seat amp/ runs mix Amp and API threads, so they get no Amp thread links.
        amp_url_for_report = (
            ""
            if configuration.get("transport") == "api"
            or any(backend_of(model) != "api" for model in configuration_models(configuration))
            else state.get("amp_url", "")
        )

        def write_reports(*, ignore_json_error: bool = False) -> None:
            write_report(ledger.run_dir, state, amp_url=amp_url_for_report, manifest=manifest)
            try:
                write_json_report(ledger.run_dir, state, manifest=manifest)
            except Exception:
                if not ignore_json_error:
                    raise
        try:
            packs = {
                role: _local_file(ledger.run_dir, manifest["packs"][role], ".txt").read_text(
                    encoding="utf-8"
                )
                for role in specialists
            }
            if manifest["source_root"] != "source":
                raise ValueError("Unexpected snapshot source directory")
            digest = hashlib.sha256(b"amp-explicit-text-context-v1\0")
            for relative, info in sorted(manifest["files"].items()):
                path = _local_file(ledger.run_dir / "source", relative, None)
                raw = path.read_bytes()
                if hashlib.sha256(raw).hexdigest() != info["sha256"]:
                    raise ValueError("Snapshot integrity check failed: " + relative)
                encoded = relative.encode("utf-8")
                digest.update(len(encoded).to_bytes(8, "big"))
                digest.update(encoded)
                digest.update(len(raw).to_bytes(8, "big"))
                digest.update(raw)
            if digest.hexdigest() != state["snapshot_sha256"]:
                raise ValueError("Snapshot identity integrity check failed; start a new run")
            pack_hashes = {
                role: hashlib.sha256(text.encode("utf-8")).hexdigest() for role, text in packs.items()
            }
            if "pack_hashes" in state and state["pack_hashes"] != pack_hashes:
                raise ValueError("Evidence pack changed; cannot resume")
            if state["status"] in ("complete", "iteration_limit") and follow_up is None:
                return state
            state["pack_hashes"] = pack_hashes
            if state["status"] == "blocked" and follow_up is None:
                state["status"] = "running"
                state.pop("blocked_reason", None)
            ledger.save()

            async def turn(role: str, name: str, prompt: str) -> dict:
                cached = ledger.completed_reply(name)
                if cached is not None:
                    return cached
                # The preflight, four calls per round, two intake turns and one call each
                # for the advocate and explainer. Follow-ups have their own limit.
                limit = (
                    1
                    + 4 * max_iterations
                    + (len(INTAKE_QUESTION_LIMITS) if intake else 0)
                    + ("advocate" in helpers)
                    + ("explainer" in helpers)
                )
                ledger.enforce_call_limit(name, limit)
                ledger.begin_operation(name, role)

                def record_thread(thread_id: str) -> None:
                    ledger.record_thread(role, thread_id)

                try:
                    request = TransportRequest(
                        prompt=prompt,
                        model=call_models[role],
                        history=ledger.conversation_history(role),
                        thread_id=state["threads"].get(role),
                        cwd=ledger.run_dir,
                        timeout_seconds=call_timeout,
                        on_thread=record_thread,
                        request_id=f"{state['run_id']}:{name}",
                        base_url=configuration.get("base_url"),
                    )
                    response = await transport.invoke(request)
                    ledger.record_thread(role, response.thread_id)
                    # Keep completed raw text privately even if JSON is malformed.
                    ledger.save_response(
                        name,
                        {
                            "thread_id": response.thread_id,
                            "model": response.model,
                            "text": response.text,
                            "usage": response.usage,
                            "duration_ms": response.duration_ms,
                        },
                    )
                    try:
                        reply = parse_reply(response.text)
                    except (ValueError, TypeError) as exc:
                        reply = {"parse_error": str(exc)}
                    ledger.complete_operation(
                        name,
                        model=response.model,
                        reply=reply,
                        usage=response.usage,
                        history=response.history,
                    )
                    print(f"Completed {name} ({call_models[role]})", flush=True)
                    return reply
                except BaseException as exc:
                    ledger.fail_operation(name, exc)
                    raise

            async def preflight() -> None:
                ack = await turn(
                    "coordinator",
                    "brief",
                    RULES
                    + "You will coordinate three text-only reviewers. "
                    + 'No task context has been sent yet. Reply only {"ready":true}.',
                )
                if ack != {"ready": True}:
                    raise ValueError("Coordinator preflight did not acknowledge the tool-free contract")

            async def brief(graph_state: CouncilGraphState) -> dict:
                await preflight()
                return {}

            async def run_intake() -> None:
                record = state.setdefault("intake", {"rounds": [], "done": False})
                if record["done"]:
                    return
                # The source-free preflight still precedes the first turn that carries the task.
                await preflight()
                pack = packs[specialists[0]] if has_context else ""
                for number, limit in enumerate(INTAKE_QUESTION_LIMITS, 1):
                    if number > len(record["rounds"]):
                        answers = record["rounds"][-1]["answers"] if record["rounds"] else None
                        reply = await turn(
                            "intake",
                            f"intake-{number}",
                            intake_prompt(configuration, pack, limit, answers),
                        )
                        questions, errors = check_intake(reply, limit)
                        record["rounds"].append(
                            {"assessment": reply, "questions": questions, "errors": errors}
                        )
                        ledger.save()
                        for error in errors:
                            print(f"Intake limit: {error}", flush=True)
                    entry = record["rounds"][number - 1]
                    if entry["questions"] and "answers" not in entry:
                        # A saved assessment is asked again after an interruption
                        # without another model call.
                        entry["answers"] = validate_intake_answers(
                            entry["questions"], ask(entry["questions"], entry["assessment"])
                        )
                        ledger.save()
                    # Accepted recommendations tell the intake nothing new to follow up on.
                    if not any(answer["source"] == "user" for answer in entry.get("answers", [])):
                        break
                record["done"] = True
                ledger.save()

            async def answer_follow_up() -> dict:
                if state["status"] not in ("complete", "iteration_limit"):
                    raise ConfigurationError(
                        "A follow-up question needs a finished run; this one is " + state["status"]
                    )
                entries = state.setdefault("follow_ups", [])
                pending = bool(entries) and "answer" not in entries[-1]
                if pending and entries[-1]["question"] != follow_up:
                    raise ConfigurationError(
                        "The previous follow-up question has no saved answer; ask it again first"
                    )
                if not pending:
                    if len(entries) >= MAX_FOLLOW_UPS:
                        raise ConfigurationError(
                            f"This run already has {MAX_FOLLOW_UPS} follow-up questions; start a new run"
                        )
                    # Save the question before the call, so its answer is never
                    # attached to a different question after an interruption.
                    entries.append({"question": follow_up, "asked_at": _now()})
                    ledger.save()
                reply = await turn(
                    "coordinator",
                    f"follow-up-{len(entries)}",
                    follow_up_prompt(follow_up),
                )
                usable = _text(reply.get("answer")) and len(reply["answer"]) <= MAX_EXPLAINER
                entries[-1].update(
                    answer=reply["answer"].strip() if usable else "",
                    needs_new_run=reply.get("needs_new_run") is True,
                )
                if not usable:
                    entries[-1]["error"] = "The coordinator's reply could not be used."
                ledger.save()
                write_reports()
                return state

            if follow_up is not None:
                return await answer_follow_up()

            def settle_level() -> str:
                if "reasoning" not in state:
                    level, recommended, reason = configuration["reasoning"], None, ""
                    if level == "auto":
                        level, reason = recommended_level(state["intake"]["rounds"][0]["assessment"])
                        if level is None:
                            level, reason = (
                                "medium",
                                "The intake gave no usable recommendation, so the middle level is used.",
                            )
                        if level not in allowed:
                            level = allowed[-1]
                            reason += (
                                f" Limited to {level} by the maximum loop count of {max_iterations}."
                            )
                        recommended = level
                        if choose_level is not None:
                            level = choose_level(
                                level,
                                reason,
                                {name: planned_calls(configuration, name) for name in allowed},
                            )
                            if level not in allowed:
                                raise ValueError("The chosen reasoning level is not available")
                    state["reasoning"] = {
                        "level": level,
                        "recommended": recommended,
                        "reason": reason,
                        "source": (
                            "fixed"
                            if recommended is None
                            else "recommended"
                            if level == recommended
                            else "user"
                        ),
                    }
                    ledger.save()
                    print(
                        f"Continuing with {level} reasoning ({LEVEL_WORDS[level]}; about "
                        f"{planned_calls(configuration, level)} more model calls).",
                        flush=True,
                    )
                return state["reasoning"]["level"]

            if intake:
                await run_intake()
            answered = intake_clarifications(state.get("intake"))
            # Use the chosen reasoning level, or the loop limit for runs without levels.
            rounds = ROUNDS[settle_level()] if leveled else max_iterations
            # The devil's advocate reads the draft before the last round, which answers it.
            advocate_active = "advocate" in helpers and rounds > 1
            context_pack = packs[specialists[0]] if has_context else ""

            def challenge(iteration: int) -> list[dict] | None:
                return state.get("advocate", {}).get("objections") if iteration == rounds else None

            def specialist_node(role: str):
                async def analyse(graph_state: CouncilGraphState) -> dict:
                    iteration = graph_state["iteration"]
                    hidden, labels = (
                        peer_view(role, specialists, graph_state["previous"], iteration)
                        if leveled and iteration > 1
                        else (None, {})
                    )
                    try:
                        reply = await turn(
                            role,
                            f"iteration-{iteration}-{role}",
                            analyst_prompt(
                                role,
                                packs[role],
                                graph_state["previous"],
                                graph_state["feedback"],
                                iteration,
                                configuration,
                                has_context,
                                answered,
                                hidden,
                                challenge(iteration),
                            ),
                        )
                    except Exception as exc:  # noqa: BLE001
                        # A failed branch must not cancel completed/in-flight siblings.
                        # The fan-in refuses synthesis after all branches have settled.
                        return {"failures": {role: type(exc).__name__}}
                    return {"analyses": {role: named_responses(reply, labels)}}

                return analyse

            async def coordinate(graph_state: CouncilGraphState) -> dict:
                if graph_state["failures"]:
                    causes = "; ".join(
                        f"{role}: "
                        + state["operations"]
                        .get(f"iteration-{graph_state['iteration']}-{role}", {})
                        .get("error_detail", error)
                        for role, error in graph_state["failures"].items()
                    )
                    raise CouncilBlockedError(
                        f"A specialist failed; completed siblings were saved. {causes}. "
                        "Fix the cause, then continue with --resume."
                    )
                iteration = graph_state["iteration"]
                analyses = {role: graph_state["analyses"][role] for role in specialists}
                previous = graph_state["previous"]
                issues = []
                for role, reply in analyses.items():
                    peer_ids = {
                        item["id"]
                        for other, old in previous.items()
                        if other != role
                        for item in _objects(old, "findings")
                        if _text(item.get("id"))
                    }
                    issues.extend(
                        f"{role}: {error}"
                        for error in check_reply(
                            role,
                            reply,
                            manifest,
                            ledger.run_dir,
                            peer_ids if iteration > 1 else None,
                            every_peer=leveled,
                        )
                    )
                objections = challenge(iteration)
                synthesis = await turn(
                    "coordinator",
                    f"iteration-{iteration}-coordinator",
                    coordinator_prompt(
                        analyses,
                        issues,
                        iteration,
                        graph_state["feedback"],
                        configuration,
                        has_context,
                        answered,
                        single_round=rounds == 1,
                        disagreements=leveled,
                        objections=objections,
                    ),
                )
                issues.extend(check_reply("coordinator", synthesis, manifest, ledger.run_dir))
                if leveled:
                    # Shown to the user as written; a list that breaks the short format is
                    # trimmed and reported, not sent back for another paid round.
                    state["disagreements"], state["disagreement_errors"] = check_disagreements(synthesis)
                if objections:
                    state["objection_responses"], unanswered = check_objection_responses(
                        synthesis, objections
                    )
                    issues.extend(unanswered)
                findings = {
                    item["id"]: item
                    for reply in analyses.values()
                    for item in _objects(reply, "findings")
                    if _text(item.get("id"))
                }
                selected = [item.get("finding_id") for item in _objects(synthesis, "recommendations")]
                if any(not _text(identity) or identity not in findings for identity in selected):
                    issues.append("Coordinator selected a finding not present in current specialist results")
                for recommendation in _objects(synthesis, "recommendations"):
                    identity = recommendation.get("finding_id")
                    if _text(identity) and identity in findings:
                        supplied = _objects(findings[identity], "evidence")
                        if any(citation not in supplied for citation in _objects(recommendation, "evidence")):
                            issues.append("Coordinator evidence must come from the selected specialist finding")
                if any(
                    not any(isinstance(identity, str) and identity.startswith(role + "-") for identity in selected)
                    for role in specialists
                ):
                    issues.append("Final recommendations must include each specialist's domain")
                if not any(
                    item.get("decision") in ("propose", "verify_first")
                    for item in _objects(synthesis, "recommendations")
                ):
                    issues.append("At least one recommendation must be propose or verify_first")
                # The explainer has not run yet, and the advocate only after its round.
                expected = [
                    name
                    for name in call_models
                    if name != "explainer" and (name != "advocate" or "advocate" in state)
                ]
                if len({state["threads"].get(name) for name in expected} - {None}) != len(expected):
                    issues.append(
                        "Every council member needs its own model thread"
                        if leveled
                        else f"Exactly {'five' if intake else 'four'} distinct model threads are required"
                    )
                if iteration == 1 and rounds > 1:
                    issues.append("A peer-critique iteration is still required")
                state["iterations"] = [
                    entry for entry in state["iterations"] if entry["iteration"] < iteration
                ]
                state["iterations"].append(
                    {
                        "iteration": iteration,
                        "analyses": analyses,
                        "coordinator": synthesis,
                        "issues": issues,
                    }
                )
                state["coordinator"] = synthesis
                state["verification_errors"] = issues
                # With a devil's advocate only the last round, which answers it, can complete.
                complete = (
                    not issues
                    and synthesis.get("complete") is True
                    and not (advocate_active and iteration < rounds)
                )
                state["status"] = (
                    "complete"
                    if complete
                    else "iteration_limit"
                    if iteration == rounds
                    else "running"
                )
                if state["status"] != "running":
                    state.setdefault("finished_at", _now())
                ledger.save()
                if state["status"] == "running" and advocate_active and iteration == rounds - 1:
                    reply = await turn(
                        "advocate",
                        "advocate",
                        advocate_prompt(configuration, context_pack, synthesis, answered),
                    )
                    kept, errors = check_objections(reply)
                    state["advocate"] = {"objections": kept, "errors": errors}
                    ledger.save()
                write_reports()
                questions = synthesis.get("next_questions")
                feedback = issues + (
                    [q for q in questions if _text(q)] if isinstance(questions, list) else []
                )
                return {"iteration": iteration + 1, "previous": analyses, "feedback": feedback}

            def next_round(graph_state: CouncilGraphState) -> list[str] | str:
                return list(specialists) if state["status"] == "running" else END

            graph = StateGraph(CouncilGraphState)
            graph.add_node("brief", brief)
            graph.add_edge(START, "brief")
            for role in specialists:
                graph.add_node(role, specialist_node(role))
                graph.add_edge("brief", role)
            graph.add_node("coordinator", coordinate)
            graph.add_edge(list(specialists), "coordinator")
            graph.add_conditional_edges("coordinator", next_round, [*specialists, END])
            # The JSON operation ledger is the only durable state. No graph retries or
            # second checkpointer may replay a model call whose outcome is unknown.
            compiled = graph.compile()
            with tracing_context(enabled=False):
                async with asyncio.timeout(total_timeout):
                    await compiled.ainvoke(
                        {
                            "iteration": 1,
                            "previous": {},
                            "feedback": [],
                            "analyses": {},
                            "failures": {},
                        },
                        config={"recursion_limit": 2 * max_iterations + 3, "max_concurrency": 3},
                    )
            if "explainer" in helpers and "explainer" not in state:
                # Runs after the council has finished and outside its total timeout, so a
                # failed rewrite costs the plain-language section, never the answer.
                try:
                    reply = await turn(
                        "explainer",
                        "explainer",
                        explainer_prompt(
                            configuration,
                            state["coordinator"],
                            answered,
                            state.get("disagreements", []),
                            state["status"] == "complete",
                        ),
                    )
                    state["explainer"] = check_explainer(reply)
                except Exception as exc:  # noqa: BLE001
                    state["explainer"] = {
                        "plain_answer": "",
                        "example": "",
                        "next_step": "",
                        "errors": [
                            f"The plain-language rewrite failed ({type(exc).__name__}); read the answer below."
                        ],
                    }
                ledger.save()
                write_reports()
            print(
                "<promise>COMPLETE</promise>"
                if state["status"] == "complete"
                else "<promise>BLOCKED:iteration_limit</promise>",
                flush=True,
            )
            return state
        except BaseException as exc:
            # A finished run keeps its result when a later follow-up or rewrite fails.
            if "finished_at" not in state and follow_up is None:
                ledger.mark_blocked(type(exc).__name__)
                write_reports(ignore_json_error=True)
            raise
