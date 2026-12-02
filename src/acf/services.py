"""Normalize service endpoints using addresses resolved on the Docker host."""
from __future__ import annotations

from .addresses import published_host
from .runtime import service_endpoints
from .runtime.service_endpoints import (
    CONTROL_LABELS, KNOWN_ENDPOINTS, LOCAL_PORTS, host_port, service_controls,
)


def endpoint_address(port, protocol, listeners, published, container_ip, path='/', *, advertise_host='', docker_host=None):
    return service_endpoints.endpoint_address(
        port, protocol, listeners, published, container_ip, path,
        resolve_host=published_host, advertise_host=advertise_host, docker_host=docker_host,
    )


def service_items(services, listeners, published, container_ip, settings, *, docker_host=None):
    return service_endpoints.service_items(
        services, listeners, published, container_ip, settings,
        resolve_host=published_host, docker_host=docker_host,
    )
