"""Independent Inhouses cog."""

from redbot.core import errors
from redbot.core.bot import Red
from redbot.core.utils import get_end_user_data_statement

from .inhouses import Inhouses

__red_end_user_data_statement__ = get_end_user_data_statement(__file__)


async def setup(bot: Red):
    if bot.get_cog("ScrimsLoL") is not None or bot.get_command("inhouse") is not None:
        raise errors.CogLoadError("Descarga ScrimsLoL y cualquier otro cog que registre /inhouse antes de cargar Inhouses.")
    cog = Inhouses(bot)
    await bot.add_cog(cog)
    cog._dashboard_register()
