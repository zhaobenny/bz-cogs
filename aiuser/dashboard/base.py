from redbot.core import commands
from redbot.core.bot import Red

from aiuser.types.abc import MixinMeta

from .consent_page import opt_consent
from .main_page import main
from .memories_page import memories_page
from .settings_page import (
    bot_settings_page,
    legacy_bot_defaults_page,
    legacy_bot_settings_page,
    legacy_settings_page,
    settings_page,
)


class DashboardIntegration(MixinMeta):
    bot: Red
    main = main
    memories_page = memories_page
    opt_consent = opt_consent
    settings_page = settings_page
    bot_settings_page = bot_settings_page
    legacy_settings_page = legacy_settings_page
    legacy_bot_defaults_page = legacy_bot_defaults_page
    legacy_bot_settings_page = legacy_bot_settings_page

    @commands.Cog.listener()
    async def on_dashboard_cog_add(self, dashboard_cog: commands.Cog) -> None:
        dashboard_cog.rpc.third_parties_handler.add_third_party(self)
