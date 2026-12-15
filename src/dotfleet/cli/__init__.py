"""Command-line entry point shared by the installed script and module runners."""


def main() -> int:
    try:
        from dotfleet.cli import commands

        return commands.main()
    except KeyboardInterrupt:
        # Ctrl-C can arrive during imports, before command-level reporting exists.
        return 130
