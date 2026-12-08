from .admin import router as admin_router, client_snippets_router
from .proxy import router as proxy_router
from .v2_proxy import router as v2_proxy_router
from .backends import router as backends_router, servers_router
from .owners import router as owners_router
from .users import router as users_router
from .settings import router as settings_router
from .audit import router as audit_router
from .dashboard import router as dashboard_router
from .bots import router as bots_router
from .ui import router as ui_router
from .spa import router as spa_router
from .auth_aux import router as auth_aux_router

from .aliases import router as aliases_router
from .spend import router as spend_router
from .alerts import router as alerts_router
from .notifications import router as notifications_router
