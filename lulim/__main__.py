"""Start LuLiM: `lulim`, or `python3 -m lulim` from the source folder."""
import argparse

from . import __version__


def main() -> None:
    ap = argparse.ArgumentParser(prog="lulim", description="LuLiM: chat with local LLMs in Ollama")
    ap.add_argument("--install-menu", action="store_true", help="add the applications-menu entry and icon")
    ap.add_argument("--uninstall-menu", action="store_true", help="remove the applications-menu entry and icon")
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = ap.parse_args()

    if args.install_menu or args.uninstall_menu:
        from . import desktop
        desktop.install_menu() if args.install_menu else desktop.uninstall_menu()
        return

    from .app import MyApp
    MyApp().mainloop()


if __name__ == "__main__":
    main()
