"""卡12 FastAPI 表现层公开入口。"""

from app.api.errors import install_error_handlers
from app.api.routes import router

__all__ = ["install_error_handlers", "router"]
