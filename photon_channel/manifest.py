from nanobot.channels._manifest import field
from nanobot.channels.contracts import ChannelSetupSpec
from nanobot.channels.plugin import ChannelPlugin
from nanobot.channels.reply_formats import PLAIN_TEXT

# Credentials come from the PHOTON_* environment variables that Photon writes
# when it deploys the template, so none of them is a setup field here.
SETUP_SPEC = ChannelSetupSpec(
    fields={
        "allowFrom": field("list"),
        "platforms": field("list"),
        "replyInThread": field("bool", default=False),
        "readReceipts": field("bool", default=True),
        "typing": field("bool", default=True),
        "maxMessageChars": field("int", default=4000),
    },
    official_url="https://photon.codes/docs/beta",
)

PLUGIN = ChannelPlugin(
    name="photon",
    display_name="Photon (iMessage, SMS)",
    runtime=f"{__package__}.runtime:PhotonChannel",
    setup=SETUP_SPEC,
    # Installed into the image from the hash-locked requirements.txt. Declaring
    # them here would let nanobot try to install them at startup.
    dependencies=(),
    reply_format=PLAIN_TEXT,
)
