import os
from dataclasses import replace

from configs.justlo_us import bot_class, config as us_config


# Use the US extractor and console workflow with a separate UK browser session.
config = replace(
    us_config,
    platform="Justlo UK",
    cdp_url="http://127.0.0.1:9236",
    profile="justlo_uk",
    tab1_pattern="justlo.uk",
    tab1_url="https://www.justlo.uk/login",
    login_url="https://www.justlo.uk/login",
    mod_url="https://www.justlo.uk/community-Mod",
    username=os.environ.get("JUSTLO_UK_USERNAME", ""),
    password=os.environ.get("JUSTLO_UK_PASSWORD", ""),
    chameleon_chat=os.environ.get("JUSTLO_US_CHAMELEON_CHAT", "Justlo US"),
    chameleon_workspace_tab=os.environ.get("JUSTLO_US_CHAMELEON_TAB", "Justlo"),
    additional_instructions="Write the reply in natural British English.",
)
config.chameleon_html_adapter = us_config.chameleon_html_adapter
