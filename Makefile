.PHONY: install backend frontend test desk-assets verify-e2e

install:
	cd backend && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
	cd frontend && npm ci

backend:
	cd backend && ./run.sh

frontend:
	cd frontend && npm run dev

test:
	cd backend && .venv/bin/python -m pytest tests/ -q

desk-assets:
	python3 scripts/build_desk_assets.py

verify-e2e:
	/opt/fe29-browser/bin/python verify/e2e_desk_contract.py
