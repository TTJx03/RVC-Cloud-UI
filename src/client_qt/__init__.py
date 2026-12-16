"""PySide6 UI layer for RVCLink (new, isolated from the Tkinter UI).

Only presentation + a thin adapter live here.  All business logic is
reused from ``client.cloud`` / ``client.protocol_client`` /
``client.config`` / ``client.ssh_parse`` and the non-UI audio helpers
in ``client.app`` -- see UI_MIGRATION.md for the protection list.
"""
