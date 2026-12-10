"""ASGI entry point for Uvicorn."""

from inventory_app.web import app

__all__ = ["app"]
