import socket

from terminan.server import Handler, Server


def test_a_burst_of_connections_waits_instead_of_being_refused():
    """The server is bound but does not accept yet: all of a page's requests must find a place in the queue."""
    server, clients = Server(("127.0.0.1", 0), Handler), []
    try:
        for _ in range(60):
            clients.append(socket.create_connection(server.server_address, timeout=2))
    finally:
        for c in clients:
            c.close()
        server.server_close()
    assert len(clients) == 60
