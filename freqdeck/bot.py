import httpx


TRADE_API = "http://trade:8080/api/v1"
BACKTEST_API = "http://backtest:8080/api/v1"
UNREACHABLE = "Starting or unreachable"


class BotAPI:
    def __init__(self, client: httpx.AsyncClient, password: str, url: str = TRADE_API):
        self.client = client
        self.url = url
        self.auth = ("freqdeck", password)

    async def status(self) -> str:
        try:
            response = await self.client.get(f"{self.url}/show_config", auth=self.auth)
            response.raise_for_status()
            state = response.json()["state"].lower()
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
            return UNREACHABLE
        return {"running": "Running", "stopped": "Stopped", "paused": "Paused"}.get(
            state, UNREACHABLE
        )

    async def command(self, command: str, *, payload: dict | None = None) -> None:
        response = await self.client.post(f"{self.url}/{command}", auth=self.auth, json=payload)
        response.raise_for_status()

    async def emergency_stop(self, *, close_open: bool) -> list[str]:
        failures = []
        commands: list[tuple[str, str, dict | None]] = [("stopbuy", "pause new entries", None)]
        if close_open:
            commands.append(
                (
                    "forceexit",
                    "request exits for open trades",
                    {"tradeid": "all", "ordertype": "market"},
                )
            )
        commands.append(("stop", "stop the bot", None))
        for command, label, payload in commands:
            try:
                await self.command(command, payload=payload)
            except httpx.HTTPError:
                failures.append(label)
        return failures

    async def frequi_tokens(self) -> dict[str, str]:
        response = await self.client.post(f"{self.url}/token/login", auth=self.auth)
        response.raise_for_status()
        tokens = response.json()
        return {"accessToken": tokens["access_token"], "refreshToken": tokens["refresh_token"]}
