<h1 align="center">
<b>Olas Operate Middleware</b>
</h1>

A cross-platform python package used to run autonomous agents powered by the OLAS Network.

## Getting Started

Install using
```
pip install olas-operate-middleware
```

Start the daemon service using
```
echo '{"token": "<token>", "allowed_origin": "http://localhost:<port>"}' | python -m operate.cli daemon
```

The daemon reads that line from stdin before it starts, and then serves only requests that send `Authorization: Bearer <token>`. See [docs/api.md](docs/api.md#launch-config).

## License

- [Apache 2.0](LICENSE)

## Security

- [Security Policy](SECURITY.md)
