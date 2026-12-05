# Configuração dos testes: roda sempre em modo desenvolvimento (sem exigir
# os segredos de produção) e com o projeto no sys.path.
import os
import sys
from pathlib import Path

os.environ.setdefault("ENVIRONMENT", "development")
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
