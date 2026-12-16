"""Startup splash assets, embedded as base64 text (split).

The GitHub push tool rejects large/binary files, so the splash
frames (startup_frames/frame_*.jpg, 65 frames at 10 fps, 854px,
pre-extracted from RVC_Cloud_startup_1080p_30fps.mp4) and
startup_poster.png (JPEG-encoded fallback poster; PIL sniffs
content) are zipped, base64-encoded and split across
startup_assets_0.py .. startup_assets_7.py, each <1 MB.
client.app extracts DATA to a temp dir at runtime when no
on-disk assets/ directory is present. Generated files --
regenerate rather than editing by hand.
"""

try:
    from . import (
        startup_assets_0,
        startup_assets_1,
        startup_assets_2,
        startup_assets_3,
        startup_assets_4,
        startup_assets_5,
        startup_assets_6,
        startup_assets_7,
    )
except ImportError:  # direct module import (tests / scripts)
    from client import (
        startup_assets_0,
        startup_assets_1,
        startup_assets_2,
        startup_assets_3,
        startup_assets_4,
        startup_assets_5,
        startup_assets_6,
        startup_assets_7,
    )

DATA = (
    startup_assets_0.DATA
    + startup_assets_1.DATA
    + startup_assets_2.DATA
    + startup_assets_3.DATA
    + startup_assets_4.DATA
    + startup_assets_5.DATA
    + startup_assets_6.DATA
    + startup_assets_7.DATA
)
