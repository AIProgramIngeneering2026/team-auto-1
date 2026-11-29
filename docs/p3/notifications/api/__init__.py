"""Тонкий HTTP API слой поверх ядра (docs/api/openapi.yaml)."""

from notifications.api.app import create_app

__all__ = ["create_app"]
