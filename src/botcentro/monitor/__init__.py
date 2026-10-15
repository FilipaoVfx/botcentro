"""Monitor de observabilidad de botcentro: la misma vista que el dashboard de botRepos.

    BOTCENTRO_MONITOR_TOKEN=... uvicorn botcentro.monitor.server:app --host 127.0.0.1 --port 8730

Solo lectura y solo agregados. nginx lo publica en /botcentro/ del host de botRepos.
"""
