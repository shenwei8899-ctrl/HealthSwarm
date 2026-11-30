"""ASGI反复取消下，SSE短事务必须完成提交/连接归还后结束。"""

import ast
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import anyio
import pytest

from test.unit.services.test_health_answer_stream_publication import dependency_modules, source_functions


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name", ["validate_health_stream_publication", "_load_stream_run_for_user", "_load_stream_run"]
)
@pytest.mark.parametrize("protected", [True, False])
async def test_sse_transaction_cleanup_survives_asgi_cancel_scope(name, protected):
    """移除shield的负控重现清理被重复取消，真实AnyIO作用域决定结果。"""
    entered, release = anyio.Event(), anyio.Event()
    outcomes = []
    db, run = object(), object()

    @asynccontextmanager
    async def session():
        """保留数据库上下文的异步提交和关闭时序。"""
        outcomes.append("open")
        try:
            yield db
            await anyio.sleep(0)
            outcomes.append("commit")
        finally:
            await anyio.sleep(0)
            outcomes.append("close")

    async def read(*args, **kwargs):
        """模拟已进入短事务时TCP断连，等待测试释放当前读取。"""
        entered.set()
        await release.wait()
        outcomes.append("read")
        return run

    path = Path(__file__).resolve().parents[3] / "package/yuxi/services/agent_run_service.py"
    scope = {
        "pg_manager": SimpleNamespace(get_async_session_context=session),
        "AgentRunRepository": lambda _: SimpleNamespace(get_run=read, get_run_for_user=read),
    }
    namespace = source_functions(path, [name], scope)
    if not protected:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        node = next(item for item in tree.body if isinstance(item, ast.AsyncFunctionDef) and item.name == name)

        class RemoveShield(ast.NodeTransformer):
            """仅删除新增取消屏障，保持生产读取和清理调用原样。"""

            def visit_With(self, item):
                expression = item.items[0].context_expr
                if (
                    isinstance(expression, ast.Call)
                    and isinstance(expression.func, ast.Name)
                    and expression.func.id == "CancelScope"
                ):
                    return item.body
                return self.generic_visit(item)

        node = RemoveShield().visit(node)
        exec(compile(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])), str(path), "exec"), namespace)
    function = namespace[name]
    args = (
        (run, {"payload": {"chunk": {"validated_prefix": "首段", "citation_refs": []}}})
        if name.startswith("validate")
        else (("run", "actor") if name.endswith("for_user") else ("run",))
    )
    with patch.dict("sys.modules", dependency_modules(read, AsyncMock(), memory=AsyncMock())):
        async with anyio.create_task_group() as group:
            group.start_soon(function, *args)
            await entered.wait()
            group.cancel_scope.cancel()
            release.set()
    if protected:
        assert outcomes == ["open", "read", "commit", "close"]
    else:
        assert outcomes == ["open"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name", ["validate_health_stream_publication", "_load_stream_run_for_user", "_load_stream_run"]
)
async def test_sse_query_timeout_rolls_back_and_returns_connection(name, monkeypatch):
    """外层断连取消不能屏蔽内部查询超时，超时后仍归还连接。"""
    entered = anyio.Event()
    outcomes = []
    fail_after = anyio.fail_after

    def short_deadline(seconds):
        """加速生产五秒上限，保持真实AnyIO超时行为。"""
        assert seconds == 5
        return fail_after(0.02)

    monkeypatch.setattr(anyio, "fail_after", short_deadline)

    @asynccontextmanager
    async def session():
        """模拟异常退出时需异步完成的回滚与归还。"""
        outcomes.append("open")
        try:
            yield object()
        except TimeoutError:
            await anyio.sleep(0)
            outcomes.append("rollback")
            raise
        finally:
            await anyio.sleep(0)
            outcomes.append("close")

    async def blocked_read(*args, **kwargs):
        """模拟等待行锁的查询。"""
        entered.set()
        await anyio.sleep_forever()

    path = Path(__file__).resolve().parents[3] / "package/yuxi/services/agent_run_service.py"
    namespace = source_functions(
        path,
        [name],
        {
            "pg_manager": SimpleNamespace(get_async_session_context=session),
            "AgentRunRepository": lambda _: SimpleNamespace(get_run=blocked_read, get_run_for_user=blocked_read),
        },
    )
    args = (
        (object(), {"payload": {"chunk": {"validated_prefix": "首段", "citation_refs": []}}})
        if name.startswith("validate")
        else (("run", "actor") if name.endswith("for_user") else ("run",))
    )

    async def invoke():
        """记录超时传播，不让外层取消遮蔽清理断言。"""
        with pytest.raises(TimeoutError):
            await namespace[name](*args)
        outcomes.append("timeout")

    with patch.dict("sys.modules", dependency_modules(blocked_read, AsyncMock(), memory=AsyncMock())):
        async with anyio.create_task_group() as group:
            group.start_soon(invoke)
            await entered.wait()
            group.cancel_scope.cancel()
    assert outcomes == ["open", "rollback", "close", "timeout"]
