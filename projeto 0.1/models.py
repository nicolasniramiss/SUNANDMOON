"""
models.py — Dataclasses e tipos compartilhados entre os módulos.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Literal


@dataclass
class ImagemArtigo:
    url: str
    alt: str = ""
    largura: int = 0
    altura: int = 0


@dataclass
class ExtractionResult:
    url: str
    modo: Literal["sol", "lua"]
    texto: str | None = None
    publicado_em: datetime | None = None  # data de publicação extraída dos meta tags
    capturado_em: datetime = field(
        default_factory=lambda: datetime.now(tz=timezone.utc)
    )
    erro: str | None = None  # None indica sucesso; mensagem de exceção em caso de falha
    payload_json: str | None = None  # JSON gerado pela Fase 2 (LLM); preenchido depois
    imagens: list[ImagemArtigo] = field(default_factory=list)

    @property
    def success(self) -> bool:
        return self.erro is None and self.texto is not None
