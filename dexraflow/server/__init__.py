"""Dexraflow as a server: several customers, PostgreSQL, jobs and workers. Needs `pip install "dexraflow[server]"`.

It holds no recovery logic. What is safe to write is decided in `dexraflow/recovery/`, for the command line and for the server alike.
"""
