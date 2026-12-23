"""Unit and integration tests for per-task target state, fallback parsing, and verification modes."""

import json
from typing import Any

from fastapi.testclient import TestClient
import httpx

from sandbox_mcp.models import ExecutionResult, ExecutionStatus
from sandbox_mcp.server import SandboxServices
from sandbox_mcp.session import (
    compute_line_diff_summary,
    extract_python_code_from_message,
    inspect_python_target,
)
from sandbox_mcp.test_runner import TestMode, resolve_test_mode
from sandbox_mcp.web_app import (
    _dispatch_tool,
    _normalize_tool_call,
    create_app,
    parse_text_tool_call,
)


class _TargetAwareMockRunner:
    """Injectable mock runner simulating pytest, network isolation, and explicit timeouts."""

    def __init__(self, *, allow_network: bool = False) -> None:
        self.allow_network = allow_network
        self.calls: list[dict[str, Any]] = []

    def check_health(self) -> tuple[bool, str]:
        return True, "Mock Docker ready"

    def run(
        self,
        files: dict[str, str],
        command: list[str],
        timeout_seconds: float | None = None,
    ) -> ExecutionResult:
        self.calls.append(
            {
                "files": dict(files),
                "command": list(command),
                "timeout_seconds": timeout_seconds,
            }
        )
        if command[:3] == ["python", "-m", "pytest"]:
            sol = files.get("solution.py", "")
            if "BUGGY" in sol or "raise NotImplementedError" in sol or "n - 2" in sol and "if n <= 0" not in sol and "if n <= 1" not in sol:
                return ExecutionResult(
                    status=ExecutionStatus.RUNTIME_ERROR,
                    exit_code=1,
                    stdout=(
                        "test_solution.py::test_base_case FAILED\n"
                        "E   AssertionError: assert 0 == 1\n"
                        "=== 1 failed in 0.02s ==="
                    ),
                    stderr="",
                    duration_seconds=0.02,
                )
            return ExecutionResult(
                status=ExecutionStatus.SUCCESS,
                exit_code=0,
                stdout=(
                    "test_solution.py::test_base_case PASSED\n"
                    "test_solution.py::test_edge_case PASSED\n"
                    "=== 2 passed in 0.02s ==="
                ),
                stderr="",
                duration_seconds=0.02,
            )

        main_code = files.get("main.py", "")
        if "socket.create_connection" in main_code:
            if self.allow_network:
                return ExecutionResult(
                    status=ExecutionStatus.SUCCESS,
                    exit_code=0,
                    stdout="UNEXPECTED_NETWORK_ACCESS\n",
                    stderr="",
                    duration_seconds=0.05,
                )
            return ExecutionResult(
                status=ExecutionStatus.RUNTIME_ERROR,
                exit_code=1,
                stdout="Probing outbound TCP socket to 1.1.1.1:80 inside sandbox...\n",
                stderr="OSError: [Errno 101] Network is unreachable\n",
                duration_seconds=0.03,
            )

        if "while True:" in main_code:
            used_timeout = timeout_seconds if timeout_seconds is not None else 10.0
            return ExecutionResult(
                status=ExecutionStatus.TIMEOUT,
                exit_code=None,
                stdout="Starting bounded infinite-loop probe...\n",
                stderr="",
                duration_seconds=used_timeout,
                timed_out=True,
                error_message=f"Execution timed out after {used_timeout}s (possible infinite loop).",
            )

        return ExecutionResult(
            status=ExecutionStatus.SUCCESS,
            exit_code=0,
            stdout="ok\n",
            stderr="",
            duration_seconds=0.01,
        )


def _parse_sse_events(raw_text: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for frame in raw_text.replace("\r\n", "\n").split("\n\n"):
        for line in frame.split("\n"):
            if line.startswith("data:"):
                payload = line[5:].strip()
                if payload:
                    events.append(json.loads(payload))
    return events


def test_extract_python_code_and_ast_inspection() -> None:
    prose = "Can you explain fibonacci?"
    assert extract_python_code_from_message(prose) is None
    assert extract_python_code_from_message("hello") is None

    fenced = (
        "Here is my code:\n"
        "```python\n"
        "def fibonacci(n: int) -> int:\n"
        "    if n <= 1:\n"
        "        return n\n"
        "    return fibonacci(n - 1) + fibonacci(n - 2)\n"
        "```"
    )
    extracted = extract_python_code_from_message(fenced)
    assert extracted is not None
    assert "def fibonacci" in extracted

    inspection = inspect_python_target(extracted)
    assert inspection.entrypoint == "fibonacci"
    assert len(inspection.symbols) == 1
    assert inspection.symbols[0].params == ["n"]
    assert "def fibonacci(n: int) -> int" in inspection.symbols[0].signature

    test_only = "from solution import fibonacci\n\ndef test_fib():\n    assert fibonacci(0) == 0\n"
    assert extract_python_code_from_message(test_only) is None

    broken = inspect_python_target("def broken(:\n    pass\n")
    assert broken.entrypoint is None
    assert broken.syntax_error is not None

    diff = compute_line_diff_summary("a = 1\nb = 2\n", "a = 1\nb = 3\nc = 4\n")
    assert diff["changed"] is True
    assert diff["added_lines"] == 2
    assert diff["removed_lines"] == 1
    assert diff["diff_summary"] == "+2 / -1 lines"


def test_fallback_json_tool_parsing() -> None:
    fenced_multiline = (
        "```json\n"
        '{"name": "run_python", "arguments": {"code": "def f():\n    return 1\nprint(f())"}}\n'
        "```"
    )
    parsed = parse_text_tool_call(fenced_multiline)
    assert parsed is not None
    assert parsed[0] == "run_python"
    assert "def f():" in parsed[1]["code"]

    list_wrapped = 'Here is the call: [{"tool": "run_tests", "args": {"mode": "self_test", "solution_code": "x=1", "test_code": "def test_x(): assert True"}}]'
    parsed_list = parse_text_tool_call(list_wrapped)
    assert parsed_list is not None
    assert parsed_list[0] == "run_tests"
    assert parsed_list[1]["mode"] == "self_test"


def test_locked_problem_mode_resolution_and_normalization() -> None:
    assert resolve_test_mode(None, problem_id="palindrome") == TestMode.FIXED_TESTS
    assert resolve_test_mode("self_test", problem_id="palindrome") == TestMode.FIXED_TESTS
    assert (
        resolve_test_mode(
            "self_test",
            problem_id="palindrome",
            test_code="def test_custom(): assert True",
        )
        == TestMode.SELF_TEST
    )

    name, normalized = _normalize_tool_call(
        "run_tests",
        {
            "mode": "self_test",
            "problem_id": "merge_intervals",
            "solution_code": "def is_palindrome(value): return True",
            "test_code": "def test_custom(): assert True",
        },
        intent="debug_loop",
        active_problem_id="palindrome",
        valid_problem_ids=frozenset({"palindrome", "merge_intervals", "valid_brackets"}),
    )
    assert name == "run_tests"
    assert normalized["mode"] == "fixed_tests"
    assert normalized["problem_id"] == "palindrome"
    assert "test_code" not in normalized

    _, edge_args = _normalize_tool_call(
        "run_tests",
        {
            "mode": "fixed_tests",
            "solution_code": "wrong",
            "test_code": "def test_edge(): pass",
        },
        intent="edge_cases",
        locked_target_code="def fibonacci(n): return n",
        active_problem_id="palindrome",
    )
    assert edge_args["mode"] == "self_test"
    assert edge_args["problem_id"] is None
    assert edge_args["solution_code"] == "def fibonacci(n): return n"


def test_service_routes_locked_problem_and_validates_missing_self_tests() -> None:
    runner = _TargetAwareMockRunner()
    services = SandboxServices(runner=runner)

    challenge_result = services.run_tests(
        mode="self_test",
        solution_code="def is_palindrome(value): return True",
        problem_id="palindrome",
        task_id="route-challenge",
    )
    assert challenge_result["mode"] == "fixed_tests"
    assert challenge_result["problem_id"] == "palindrome"

    missing_tests = services.run_tests(
        mode="self_test",
        solution_code="def calculate(value): return value",
        task_id="missing-tests",
    )
    assert missing_tests["status"] == ExecutionStatus.INTERNAL_ERROR.value
    assert "`test_code` is required" in missing_tests["error_message"]
    assert len(runner.calls) == 1


def test_stub_and_unchanged_failed_attempt_feedback() -> None:
    services = SandboxServices(runner=_TargetAwareMockRunner())
    stub = "def is_palindrome(value):\n    raise NotImplementedError()\n"

    first = services.run_tests(
        mode="fixed_tests",
        solution_code=stub,
        problem_id="palindrome",
        task_id="stub-feedback",
    )
    assert first["passed"] is False
    assert "NotImplementedError" in first["tool_feedback"]

    repeated = services.run_tests(
        mode="fixed_tests",
        solution_code=stub,
        problem_id="palindrome",
        task_id="stub-feedback",
    )
    assert repeated["no_code_change"] is True
    assert "identical" in repeated["tool_feedback"]


def test_debug_loop_rejects_unrelated_replacement_target() -> None:
    runner = _TargetAwareMockRunner()
    services = SandboxServices(runner=runner)
    result = _dispatch_tool(
        services,
        "run_tests",
        {
            "mode": "self_test",
            "solution_code": "def is_palindrome(value): return True",
            "test_code": "def test_fib(): assert True",
        },
        "target-locked-debug",
        intent="debug_loop",
        locked_target_code="def fibonacci(n): return n",
    )

    assert result["status"] == ExecutionStatus.INTERNAL_ERROR.value
    assert "locked to the active target `fibonacci`" in result["error_message"]
    assert runner.calls == []


def test_duplicate_failing_tool_call_is_stopped_early(monkeypatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("SANDBOX_MODEL", "test-model")
    solution = "def fibonacci(n):\n    # BUGGY\n    return 0\n"
    tests = "def test_fibonacci():\n    assert True\n"
    model_requests = 0

    def model_response(request: httpx.Request) -> httpx.Response:
        nonlocal model_requests
        model_requests += 1
        tool_call = {
            "id": f"duplicate-{model_requests}",
            "type": "function",
            "function": {
                "name": "run_tests",
                "arguments": json.dumps(
                    {
                        "mode": "self_test",
                        "solution_code": solution,
                        "test_code": tests,
                    }
                ),
            },
        }
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [tool_call],
                        }
                    }
                ]
            },
        )

    runner = _TargetAwareMockRunner()
    client = TestClient(
        create_app(runner=runner, model_transport=httpx.MockTransport(model_response))
    )
    response = client.post(
        "/api/chat",
        json={"task_id": "repeat-failure", "message": "Verify this code"},
    )

    assert response.status_code == 200
    events = response.json()["events"]
    errors = [event["message"] for event in events if event["type"] == "error"]
    assert any("repeated the exact same failing" in message for message in errors)
    assert model_requests == 2
    assert len(runner.calls) == 1


def test_per_task_id_active_target_state_and_session_endpoint(monkeypatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("SANDBOX_MODEL", "test-model")

    def model_response(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"role": "assistant", "content": "Code recorded.", "tool_calls": []}}
                ]
            },
        )

    runner = _TargetAwareMockRunner()
    client = TestClient(
        create_app(runner=runner, model_transport=httpx.MockTransport(model_response))
    )

    empty_session = client.get("/api/session/task-alpha")
    assert empty_session.status_code == 200
    assert empty_session.json()["has_target"] is False
    assert empty_session.json()["active_code"] is None

    fib_code = "def fibonacci(n: int) -> int:\n    return n if n <= 1 else fibonacci(n - 1) + fibonacci(n - 2)\n"
    res = client.post(
        "/api/chat",
        json={"task_id": "task-alpha", "message": f"```python\n{fib_code}```"},
    )
    assert res.status_code == 200
    session_alpha = res.json()["session"]
    assert session_alpha["has_target"] is True
    assert session_alpha["active_entrypoint"] == "fibonacci"
    assert session_alpha["active_filename"] == "solution.py"

    # Separate task_id stays isolated
    session_beta = client.get("/api/session/task-beta").json()
    assert session_beta["has_target"] is False

    # Seeding a challenge via POST /api/session/{task_id}
    seeded = client.post("/api/session/task-beta", json={"problem_id": "merge_intervals"})
    assert seeded.status_code == 200
    assert seeded.json()["active_entrypoint"] == "merge_intervals"
    assert seeded.json()["problem_id"] == "merge_intervals"


def test_edge_cases_and_debug_loop_require_target_when_empty(monkeypatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)

    runner = _TargetAwareMockRunner()
    client = TestClient(create_app(runner=runner))

    for intent in ("edge_cases", "debug_loop"):
        with client.stream(
            "POST",
            "/api/chat/stream",
            json={"task_id": "empty-task", "message": f"Run {intent}", "intent": intent},
        ) as resp:
            assert resp.status_code == 200
            events = _parse_sse_events("".join(resp.iter_text()))

        types = [e["type"] for e in events]
        assert "target_required" in types
        assert "assistant_message" in types
        msg = next(e["content"] for e in events if e["type"] == "assistant_message")
        assert "No active target Python code" in msg
        assert "is_palindrome" not in msg
    assert runner.calls == []


def test_edge_cases_mode_binds_to_active_fibonacci_and_blocks_drift(monkeypatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("SANDBOX_MODEL", "test-model")

    fib_code = (
        "def fibonacci(n: int) -> int:\n"
        "    if n <= 1:\n"
        "        return n\n"
        "    return fibonacci(n - 1) + fibonacci(n - 2)\n"
    )
    captured_prompts: list[str] = []
    round_num = 0

    def model_response(request: httpx.Request) -> httpx.Response:
        nonlocal round_num
        round_num += 1
        body = json.loads(request.content)
        captured_prompts.append(body["messages"][-1]["content"])
        if round_num == 1:
            # Even if the model tries to drift solution_code to is_palindrome, backend enforces active_code!
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_edge_1",
                                        "type": "function",
                                        "function": {
                                            "name": "run_tests",
                                            "arguments": json.dumps(
                                                {
                                                    "mode": "self_test",
                                                    "solution_code": "def is_palindrome(s): return True",
                                                    "test_code": (
                                                        "from solution import fibonacci\n\n"
                                                        "def test_base_case():\n"
                                                        "    assert fibonacci(0) == 0\n"
                                                        "    assert fibonacci(1) == 1\n\n"
                                                        "def test_edge_case():\n"
                                                        "    assert fibonacci(6) == 8\n"
                                                    ),
                                                }
                                            ),
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "Edge-case tests for `fibonacci` passed.",
                            "tool_calls": [],
                        }
                    }
                ]
            },
        )

    runner = _TargetAwareMockRunner()
    client = TestClient(
        create_app(runner=runner, model_transport=httpx.MockTransport(model_response))
    )
    client.post("/api/session/fib-task", json={"code": fib_code})

    with client.stream(
        "POST",
        "/api/chat/stream",
        json={
            "task_id": "fib-task",
            "message": "Run Edge Cases verification",
            "intent": "edge_cases",
        },
    ) as resp:
        assert resp.status_code == 200
        events = _parse_sse_events("".join(resp.iter_text()))

    assert "def fibonacci(n: int) -> int" in captured_prompts[0]
    assert "do not invent runtime type-checking assertions" in captured_prompts[0]
    assert len(runner.calls) == 1
    assert "def fibonacci" in runner.calls[0]["files"]["solution.py"]
    assert "is_palindrome" not in runner.calls[0]["files"]["solution.py"]

    test_events = [e for e in events if e["type"] == "test_attempt"]
    assert len(test_events) == 1
    assert test_events[0]["result"]["passed"] is True

    session_events = [e for e in events if e["type"] == "session_state"]
    assert session_events[-1]["active_entrypoint"] == "fibonacci"


def test_debug_loop_autonomous_patch_records_attempts_and_diffs(monkeypatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("SANDBOX_MODEL", "test-model")

    buggy_fib = "def fibonacci(n: int) -> int:\n    # BUGGY\n    return 0\n"
    fixed_fib = (
        "def fibonacci(n: int) -> int:\n"
        "    if n <= 1:\n"
        "        return n\n"
        "    return fibonacci(n - 1) + fibonacci(n - 2)\n"
    )
    fib_tests = (
        "from solution import fibonacci\n\n"
        "def test_base_case():\n"
        "    assert fibonacci(1) == 1\n"
    )

    round_num = 0

    def model_response(request: httpx.Request) -> httpx.Response:
        nonlocal round_num
        round_num += 1
        body = json.loads(request.content)
        if round_num == 1:
            # Verify the model receives the failing Attempt #1 details automatically
            assert "Attempt #1" in body["messages"][-1]["content"]
            assert "test_base_case" in body["messages"][-1]["content"]
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_fix_1",
                                        "type": "function",
                                        "function": {
                                            "name": "run_tests",
                                            "arguments": json.dumps(
                                                {
                                                    "mode": "self_test",
                                                    "solution_code": fixed_fib,
                                                    "test_code": fib_tests,
                                                }
                                            ),
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "Fixed `fibonacci` on Attempt #2.",
                            "tool_calls": [],
                        }
                    }
                ]
            },
        )

    runner = _TargetAwareMockRunner()
    app = create_app(runner=runner, model_transport=httpx.MockTransport(model_response))
    services: SandboxServices = app.state.sandbox_services
    client = TestClient(app)
    client.get("/api/session/debug-task")
    scoped_task_id = f"web:{client.cookies.get('sandbox_session')}:debug-task"
    services.set_active_target(
        scoped_task_id,
        buggy_fib,
        filename="solution.py",
        active_test_code=fib_tests,
    )

    res = client.post(
        "/api/chat",
        json={
            "task_id": "debug-task",
            "message": "Run Debug Loop",
            "intent": "debug_loop",
        },
    )
    assert res.status_code == 200
    events = res.json()["events"]
    attempts = [e["result"] for e in events if e["type"] == "test_attempt"]
    assert len(attempts) == 2
    assert attempts[0]["attempt_number"] == 1
    assert attempts[0]["passed"] is False
    assert attempts[1]["attempt_number"] == 2
    assert attempts[1]["passed"] is True
    assert attempts[1]["diff_summary"] is not None
    assert attempts[1]["added_lines"] > 0

    session = client.get("/api/session/debug-task").json()
    assert "if n <= 1:" in session["active_code"]


def test_network_block_probe_verifies_isolation_and_preserves_target() -> None:
    fib_code = "def fibonacci(n: int) -> int:\n    return n\n"

    # Case 1: Network blocked (expected PASS)
    blocked_runner = _TargetAwareMockRunner(allow_network=False)
    client = TestClient(create_app(runner=blocked_runner))
    client.post("/api/session/net-task", json={"code": fib_code})

    res = client.post(
        "/api/chat",
        json={
            "task_id": "net-task",
            "message": "Verify network isolation",
            "intent": "network_block",
        },
    )
    assert res.status_code == 200
    tool_results = [e["result"] for e in res.json()["events"] if e["type"] == "tool_result"]
    assert len(tool_results) == 1
    probe = tool_results[0]
    assert probe["probe_type"] == "network_block"
    assert probe["isolation_verified"] is True
    assert probe["security_check"] == "PASS"
    assert probe["verdict"] == "PASS"
    assert probe["telemetry"]["probe_type"] == "network_block"
    assert probe["telemetry"]["isolation_verified"] is True
    assert "Network is unreachable" in probe["stderr"]

    # Active target code must remain untouched
    session = client.get("/api/session/net-task").json()
    assert session["active_code"] == fib_code
    assert session["active_entrypoint"] == "fibonacci"

    # Case 2: Unexpected network access -> FAIL
    open_runner = _TargetAwareMockRunner(allow_network=True)
    open_client = TestClient(create_app(runner=open_runner))
    open_res = open_client.post(
        "/api/chat",
        json={"task_id": "net-open", "message": "Verify network", "intent": "network_block"},
    )
    open_probe = [e["result"] for e in open_res.json()["events"] if e["type"] == "tool_result"][0]
    assert open_probe["isolation_verified"] is False
    assert open_probe["security_check"] == "FAIL"


def test_timeout_guard_probe_uses_short_timeout_and_preserves_target() -> None:
    fib_code = "def fibonacci(n: int) -> int:\n    return n\n"
    runner = _TargetAwareMockRunner()
    client = TestClient(create_app(runner=runner))
    client.post("/api/session/timeout-task", json={"code": fib_code})

    res = client.post(
        "/api/chat",
        json={
            "task_id": "timeout-task",
            "message": "Verify timeout guard",
            "intent": "timeout_guard",
        },
    )
    assert res.status_code == 200
    assert len(runner.calls) == 1
    assert runner.calls[0]["timeout_seconds"] == 2.0

    probe = [e["result"] for e in res.json()["events"] if e["type"] == "tool_result"][0]
    assert probe["probe_type"] == "timeout_guard"
    assert probe["status"] == "timeout"
    assert probe["timed_out"] is True
    assert probe["timeout_verified"] is True
    assert probe["security_check"] == "PASS"
    assert probe["verdict"] == "PASS"
    assert probe["telemetry"]["timeout_seconds"] == 2.0
    assert probe["telemetry"]["timed_out"] is True

    session = client.get("/api/session/timeout-task").json()
    assert session["active_code"] == fib_code
    assert session["active_entrypoint"] == "fibonacci"


def test_network_probe_does_not_treat_unrelated_oserror_as_isolation() -> None:
    class PermissionErrorRunner(_TargetAwareMockRunner):
        def run(
            self,
            files: dict[str, str],
            command: list[str],
            timeout_seconds: float | None = None,
        ) -> ExecutionResult:
            if "socket.create_connection" in files.get("main.py", ""):
                self.calls.append(
                    {
                        "files": dict(files),
                        "command": list(command),
                        "timeout_seconds": timeout_seconds,
                    }
                )
                return ExecutionResult(
                    status=ExecutionStatus.RUNTIME_ERROR,
                    exit_code=1,
                    stdout="Probe started.\n",
                    stderr="OSError: [Errno 13] Permission denied\n",
                    duration_seconds=0.01,
                )
            return super().run(files, command, timeout_seconds)

    client = TestClient(create_app(runner=PermissionErrorRunner()))
    response = client.post(
        "/api/chat",
        json={"task_id": "network-error", "message": "Check network", "intent": "network_block"},
    )

    assert response.status_code == 200
    probe = next(
        event["result"]
        for event in response.json()["events"]
        if event["type"] == "tool_result"
    )
    assert probe["security_check"] == "FAIL"
    assert probe["telemetry"]["status"] == "runtime_error"
    assert probe["telemetry"]["isolation_verified"] is False


def test_edge_cases_requires_implementation_for_unimplemented_stub(monkeypatch) -> None:
    """Edge Cases on a starter stub (raise NotImplementedError) must not run failing tests."""
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)

    runner = _TargetAwareMockRunner()
    client = TestClient(create_app(runner=runner))
    client.post("/api/session/bracket-stub", json={"problem_id": "valid_brackets"})

    with client.stream(
        "POST",
        "/api/chat/stream",
        json={
            "task_id": "bracket-stub",
            "problem_id": "valid_brackets",
            "message": "Execute Edge Cases verification on the current sandbox target.",
            "intent": "edge_cases",
        },
    ) as resp:
        assert resp.status_code == 200
        events = _parse_sse_events("".join(resp.iter_text()))

    types = [e["type"] for e in events]
    assert "target_required" in types
    assert "test_attempt" not in types
    msg = next(e["content"] for e in events if e["type"] == "assistant_message")
    assert "unimplemented stub" in msg
    assert "Solve" in msg
    assert runner.calls == []


def test_edge_cases_on_buggy_code_does_not_loop_or_emit_preflight_attempt(monkeypatch) -> None:
    """Edge Cases on an actual implementation handles missing test_code and failing tests cleanly."""
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("SANDBOX_MODEL", "test-model")

    buggy_code = "def is_palindrome(text: str) -> bool:\n    # BUGGY\n    return False\n"
    round_num = 0
    captured_tool_results: list[dict[str, Any]] = []

    def model_response(request: httpx.Request) -> httpx.Response:
        nonlocal round_num
        round_num += 1
        body = json.loads(request.content)
        for msg in body["messages"]:
            if msg.get("role") == "tool":
                captured_tool_results.append(json.loads(msg["content"]))

        if round_num == 1:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_missing_tests",
                                        "type": "function",
                                        "function": {
                                            "name": "run_tests",
                                            "arguments": json.dumps(
                                                {
                                                    "mode": "self_test",
                                                    "solution_code": buggy_code,
                                                }
                                            ),
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                },
            )
        if round_num == 2:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_edge_buggy",
                                        "type": "function",
                                        "function": {
                                            "name": "run_tests",
                                            "arguments": json.dumps(
                                                {
                                                    "mode": "self_test",
                                                    "solution_code": buggy_code,
                                                    "test_code": "from solution import is_palindrome\n\ndef test_empty():\n    assert is_palindrome('') is True\n",
                                                }
                                            ),
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "Edge-case test failed on empty string.",
                            "tool_calls": [],
                        }
                    }
                ]
            },
        )

    runner = _TargetAwareMockRunner()
    client = TestClient(create_app(runner=runner, model_transport=httpx.MockTransport(model_response)))
    client.post("/api/session/pal-edge", json={"code": buggy_code})

    res = client.post(
        "/api/chat",
        json={
            "task_id": "pal-edge",
            "message": "Execute Edge Cases verification on the current sandbox target.",
            "intent": "edge_cases",
        },
    )
    assert res.status_code == 200
    events = res.json()["events"]
    errors = [e["message"] for e in events if e["type"] == "error"]
    assert errors == []

    attempts = [e["result"] for e in events if e["type"] == "test_attempt"]
    assert len(attempts) == 1
    assert attempts[0]["no_code_change"] is False
    assert "tool_feedback" not in attempts[0]
    assert "You must provide a complete, modified implementation" not in (attempts[0].get("error_message") or "")
    assert attempts[0]["passed"] is False
    assert len(captured_tool_results) >= 1
