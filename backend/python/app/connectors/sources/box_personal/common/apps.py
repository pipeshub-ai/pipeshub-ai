from app.config.constants.arangodb import AppGroups, Connectors
from app.connectors.core.interfaces.connector.apps import App


class BoxPersonalApp(App):
    def __init__(self, connector_id: str) -> None:
        super().__init__(Connectors.BOX_PERSONAL, AppGroups.BOX, connector_id)
