from .config import load_settings
from .mcp_tools import create_mcp_http_app


def create_app():
    return create_mcp_http_app(load_settings())
