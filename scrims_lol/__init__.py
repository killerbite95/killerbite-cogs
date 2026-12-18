from redbot.core.bot import Red
from redbot.core.utils import get_end_user_data_statement

from .scrims_lol import ScrimsLoL

__red_end_user_data_statement__ = get_end_user_data_statement(__file__)


async def setup(bot: Red) -> None:
    cog = ScrimsLoL(bot)
    await bot.add_cog(cog)
    # Retry after Red has finished adding the cog; Dashboard can already be loaded.
    cog._dashboard_register()
