# The headers the API expects from its ingress (V6-40, D2/D4).
#
# The ingress terminates the client connection and talks to the API over the
# private network, so it has to say who the caller was: `X-Forwarded-For`
# carries the visitor's address, `X-Forwarded-Proto` the scheme the client
# used, and `Host` the public name. The API reads the forwarded address
# itself and only honours it from a peer it trusts (TRUSTED_PROXY_IPS, or a
# loopback/private peer for the rate limiter), so these headers are only
# honoured because the API is not reachable except through this ingress.
proxy_http_version 1.1;
proxy_set_header Host $host;
proxy_set_header X-Real-IP $remote_addr;
proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
proxy_set_header X-Forwarded-Proto $scheme;
proxy_set_header X-Forwarded-Host $host;
