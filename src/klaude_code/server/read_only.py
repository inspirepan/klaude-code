"""On-demand HTTP server for persisted history only."""

from pathlib import Path

from fastapi import FastAPI

from klaude_code.app.session_index import SessionIndex
from klaude_code.server.host_guard import HostHeaderGuardMiddleware
from klaude_code.server.routes.web import router as web_router
from klaude_code.server.routes.web_api import ReadOnlyWebState
from klaude_code.server.routes.web_api import router as web_api_router


def create_read_only_app(*, home_dir: Path | None = None, web_port: int = 8765) -> FastAPI:
    home = home_dir or Path.home()
    app = FastAPI()
    app.state.web_state = ReadOnlyWebState(home_dir=home, index=SessionIndex(home=home))
    app.add_middleware(HostHeaderGuardMiddleware, web_port=web_port)
    app.include_router(web_api_router)
    app.include_router(web_router)
    return app
