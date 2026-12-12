"""python -m workspace: the service, as `python -m workspace.server` (the image runs this one).

Search processes (WS_SEARCH_WORKERS) import the main module of the process that starts them, except a package's
__main__, which multiprocessing skips: started from here, each loads only workspace.store, not the MCP server
(about 50 MB less per process)."""

if __name__ == "__main__":
    from workspace.server import main
    main()
