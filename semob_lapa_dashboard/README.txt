SEMOB — Estação da Lapa — Dashboard (FastAPI)

Como rodar:
1) Crie um .env (baseado em .env.example) e ajuste DB_*
2) Defina SEMOB_EXIT_PORTALS e SEMOB_ENTRY_PORTALS (idsPortal)
3) Instale dependências:
   pip install -r requirements.txt
4) Rode:
   uvicorn server:app --host 0.0.0.0 --port 8000

Acesse:
- http://localhost:8000/login
- após login, http://localhost:8000/
