"""Compose definition for gideon-generator."""

from gideon.host.render.engine import GENERATOR
from gideon.host.render.services.model_server import ModelServerService


class GeneratorService(ModelServerService):
    """The gideon-generator service in the Compose project."""

    turn_path = True

    def __init__(self) -> None:
        super().__init__(GENERATOR)
