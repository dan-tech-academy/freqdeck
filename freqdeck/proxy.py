import asyncio
import logging
import re

import httpx


ADMIN_LOAD = "http://proxy:2019/load"
LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
logger = logging.getLogger(__name__)


def domain_name(value: str) -> str:
    domain = value.strip().lower()
    if domain and (len(domain) > 253 or not re.fullmatch(rf"(?:{LABEL}\.)+[a-z]{{2,63}}", domain)):
        raise ValueError("Enter a DNS name without a scheme, path, or port.")
    return domain


def caddyfile(domain: str) -> str:
    domain = domain_name(domain)
    config = """
{
    admin 0.0.0.0:2019
}

(trade) {
    redir /setup /setup/ 308
    handle /setup/* {
        reverse_proxy manager:8000
    }
    handle {
        reverse_proxy trade:8080
    }
    handle_errors 502 {
        redir / /setup/ 302
        respond "Trading service is unavailable." 502
    }
}

(backtest) {
    @backtest_bridge path /setup/frequi/backtest /setup/frequi/backtest/session
    handle @backtest_bridge {
        reverse_proxy manager:8000
    }
    handle /setup/static/* {
        reverse_proxy manager:8000
    }
    handle {
        reverse_proxy backtest:8080
    }
}

"""
    if domain:
        config += f"""
:8080 {{
    redir https://{domain}{{uri}} 307
}}
:8082 {{
    redir https://{domain}:8443{{uri}} 307
}}
http://{domain} {{
    redir https://{domain}{{uri}} 308
}}
{domain} {{
    import trade
}}
{domain}:8443 {{
    import backtest
}}
"""
    else:
        config += """
:8080 {
    import trade
}
:8082 {
    import backtest
}
"""
    return config


async def load_proxy(client: httpx.AsyncClient, domain: str) -> None:
    response = await client.post(
        ADMIN_LOAD, content=caddyfile(domain), headers={"Content-Type": "text/caddyfile"}
    )
    response.raise_for_status()


async def restore_proxy(client: httpx.AsyncClient, read_domain, lock: asyncio.Lock) -> None:
    for _ in range(30):
        async with lock:
            try:
                await load_proxy(client, read_domain())
            except httpx.HTTPError:
                pass
            else:
                return
        await asyncio.sleep(2)
    logger.warning("Could not restore the saved Caddy configuration.")
