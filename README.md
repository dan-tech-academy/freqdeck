# FreqDeck

![FreqDeck — self-hosted setup for Freqtrade](freqdeck/banner.svg)

[![FreqDeck checks](https://github.com/dan-tech-academy/freqdeck/actions/workflows/freqdeck.yml/badge.svg)](https://github.com/dan-tech-academy/freqdeck/actions/workflows/freqdeck.yml)
[![License: GPL-3.0](https://img.shields.io/badge/license-GPL--3.0-blue.svg)](LICENSE)

FreqDeck is a fork of [Freqtrade](https://github.com/freqtrade/freqtrade) for running a trading bot on your own server. It adds a lightweight setup wizard and dashboard. Freqtrade still executes every order, manages Telegram trade notifications, and provides the official FreqUI dashboard and backtester.

The [English landing page](site/) is self-contained. Publish the contents of `site/` as the document root on GitHub Pages, Cloudflare Pages, or any static host. No build step is needed.

[Install](#install) · [Set up the bot](#set-up-the-bot) · [Performance and trade history](#performance-and-trade-history) · [Backtest](#backtest) · [Screenshots](#screenshots) · [Operate and troubleshoot](#operate-and-troubleshoot) · [Upstream Freqtrade](#upstream-freqtrade)

## Install

Save [`docker-compose.yml`](docker-compose.yml) in a directory on a Linux x86-64 host with Docker and Docker Compose v2.24.4 or newer. Run this from that directory:

```sh
docker compose up -d
```

Open `http://SERVER_IP:8080/` and create an admin password within 15 minutes. If the window expires, run `docker compose restart manager` and try again. No `.env` file or installer is needed.

On a VPS, restrict ports **8080** and **8082** to trusted clients with your provider firewall, or use an SSH tunnel. HTTP is not encrypted. To enable HTTPS, point a DNS name at the server, allow inbound TCP **80** and **443**, and save the domain under **Dashboard → Domain and HTTPS**. Use the HTTPS link after Caddy obtains the certificate. Allow TCP **8443** if you want HTTPS Backtest access. Clear the domain in the same form to turn HTTPS off.

To build from a checkout instead of pulling the published images, run `docker compose -f freqdeck/compose.yaml up -d --build` from the repository root.

### Alternative: Ubuntu installer

For a loopback-only install, custom ports, or an installer-managed domain, clone the repository and use `install.sh`:

```sh
git clone https://github.com/dan-tech-academy/freqdeck.git
cd freqdeck
./install.sh --domain bot.example.com
```

Point the domain at the VPS before installing. Allow TCP ports **80, 443, and 8443** in the VPS provider's firewall. Caddy obtains a certificate and serves the wizard at `https://bot.example.com/setup/`, trading FreqUI at `https://bot.example.com/`, and backtesting FreqUI at `https://bot.example.com:8443/`. The installer adds rules if UFW is already enabled, but Docker-published ports can bypass UFW. Use the provider firewall to limit access where possible.

Without a domain, the installer binds to loopback by default and prints the SSH tunnel command:

```sh
./install.sh
# Run this from your personal computer:
ssh -N -L 8080:127.0.0.1:8080 -L 8082:127.0.0.1:8082 ubuntu@VPS_IP
```

Open `http://127.0.0.1:8080/setup/` through the tunnel. For direct unencrypted IP access, explicitly opt in with `./install.sh --public-http --host VPS_IP` on each run; do not use it for real credentials. In HTTP mode, `--port` and `--backtest-port` override 8080 and 8082. The installer installs Docker and Docker Compose if missing and prints the URLs, a **wizard admin password**, and a **separate FreqUI password** for username `freqdeck`.

## Set up the bot

1. After creating your admin password (or signing in with the password printed by the installer), choose Binance, OKX, or Bybit spot; enter one or more USDT pairs, choose a bundled strategy, then set stake size and the maximum number of open trades.
2. Leave **Dry-run** selected while evaluating the bot. It uses real market data and simulated orders, with no private keys needed. To select live mode you must provide the exchange credentials (including the OKX passphrase) and type `LIVE`. Disable withdrawal permission and restrict API keys to the VPS IP if supported. FreqDeck cannot verify exchange-side key permissions.
3. Optionally create a dedicated bot with [@BotFather](https://t.me/BotFather), send it `/start`, then **Detect chats** and copy the right chat ID. **Send a test** before saving. A private chat can receive alerts and issue Freqtrade commands; groups only receive alerts. If Telegram already has a poller/webhook for the token, use a fresh token or supply the chat ID manually. The wizard sends a realized PnL summary for the previous UTC day and an API-down alert after four missed checks (about two minutes). It cannot alert if the entire VPS or manager is down.
4. Use **Dashboard** to check status and start or stop the bot. **Trade dashboard** opens FreqUI without asking for a second password. FreqUI uses its own session, so sign out there as well if you are on a shared computer. The bot boots **stopped**, including after updates or a VPS restart. Before reconfiguring a live bot, resolve open positions and stop it; do not assume stopping or editing the configuration closes positions.

The drawdown setting uses Freqtrade's native **MaxDrawdown** equity protection. It looks back seven days at closed trades and locks new entries for up to 24 hours if drawdown exceeds the chosen percentage. It does not liquidate positions or guarantee a loss limit.

## FreqDeck Pro

Go to **License** and enter your Pro key to unlock MACD Trend, Bollinger Mean Reversion, ATR Breakout, and up to five saved bot profiles. Only the active profile runs. Switching to a configured profile applies its trading and Telegram settings and restarts the bot in the stopped state. A new profile starts empty and needs trading setup. Each additional profile has its own trade database. Switching profiles does not close positions. Use separate profiles for dry-run and live trading.

To issue your own offline keys, keep the Ed25519 signing key off the server and set `DECK_LICENSE_PUBLIC_KEY` to the unpadded base64url encoding of its raw public key before starting Compose. For Polar-issued keys, set `POLAR_ORGANIZATION_ID` so the manager can validate them at activation. Optionally set `POLAR_BENEFIT_ID` to accept only keys for that benefit. If you enable this restriction, previously activated Polar keys without matching benefit information must be reactivated.

## Performance and trade history

Sign in to FreqDeck and choose **Performance** to see PnL, win rate, open and closed trade counts, drawdown, and per-pair results from your Freqtrade bot. The two charts show daily and cumulative realized PnL for the last 30 days (UTC). Use the pair and outcome filters to browse closed trades; open trades appear first when no outcome filter is selected. **Refresh** fetches the latest data without leaving the report.

## Backtest

Open **Backtest** from the FreqDeck dashboard, select 7, 30, or 90 completed UTC days, and run the active profile's strategy and pairs. If candles are missing, choose **Download candles and retry**. The test uses native strategy protections but does not simulate FreqDeck's daily realized loss cap. **Open FreqUI Backtest** is available for manual runs and FreqUI history. The service never receives live exchange credentials and uses its own data volume.

Backtests do not predict future performance. These bundled strategies are examples, not investment recommendations.

Configure **Risk Guard** in Trading setup. The daily realized loss cap pauses new entries when checked at or above the cap; it does not close trades or guarantee a loss limit. From the Dashboard, **Emergency Stop** stops the bot from managing positions. You can also request exit orders before stopping, but check order status and fills on your exchange.

## Screenshots

The setup wizard uses self-hosted Roboto and follows your system’s light or dark appearance. These desktop and mobile captures are from the running Docker Compose stack. No live orders were placed.

| Wizard sign-in | Trading setup |
| --- | --- |
| ![Wizard sign-in](freqdeck/screenshots/wizard/login-light-desktop.png) | ![Trading setup](freqdeck/screenshots/wizard/trading-light-desktop.png) |
| **Telegram setup** | **Setup complete** |
| ![Telegram setup](freqdeck/screenshots/wizard/telegram-light-desktop.png) | ![Setup complete in dry-run mode](freqdeck/screenshots/wizard/ready-light-desktop.png) |

| Wizard screen | Desktop light | Desktop dark | Mobile light | Mobile dark |
| --- | --- | --- | --- | --- |
| Sign-in | [View](freqdeck/screenshots/wizard/login-light-desktop.png) | [View](freqdeck/screenshots/wizard/login-dark-desktop.png) | [View](freqdeck/screenshots/wizard/login-light-mobile.png) | [View](freqdeck/screenshots/wizard/login-dark-mobile.png) |
| Trading | [View](freqdeck/screenshots/wizard/trading-light-desktop.png) | [View](freqdeck/screenshots/wizard/trading-dark-desktop.png) | [View](freqdeck/screenshots/wizard/trading-light-mobile.png) | [View](freqdeck/screenshots/wizard/trading-dark-mobile.png) |
| Telegram | [View](freqdeck/screenshots/wizard/telegram-light-desktop.png) | [View](freqdeck/screenshots/wizard/telegram-dark-desktop.png) | [View](freqdeck/screenshots/wizard/telegram-light-mobile.png) | [View](freqdeck/screenshots/wizard/telegram-dark-mobile.png) |
| Setup complete | [View](freqdeck/screenshots/wizard/ready-light-desktop.png) | [View](freqdeck/screenshots/wizard/ready-dark-desktop.png) | [View](freqdeck/screenshots/wizard/ready-light-mobile.png) | [View](freqdeck/screenshots/wizard/ready-dark-mobile.png) |
| Telegram error | [View](freqdeck/screenshots/wizard/telegram-error-light-desktop.png) | [View](freqdeck/screenshots/wizard/telegram-error-dark-desktop.png) | [View](freqdeck/screenshots/wizard/telegram-error-light-mobile.png) | [View](freqdeck/screenshots/wizard/telegram-error-dark-mobile.png) |
| Live confirmation | [View](freqdeck/screenshots/wizard/live-confirmation-light-desktop.png) | [View](freqdeck/screenshots/wizard/live-confirmation-dark-desktop.png) | [View](freqdeck/screenshots/wizard/live-confirmation-light-mobile.png) | [View](freqdeck/screenshots/wizard/live-confirmation-dark-mobile.png) |

The FreqDeck demo below uses Freqtrade backtest history from OKX market data and two open dry-run trades:

![FreqDeck Performance and trade history](freqdeck/screenshots/performance/report-light-desktop.png)

[Desktop dark](freqdeck/screenshots/performance/report-dark-desktop.png) · [Mobile light](freqdeck/screenshots/performance/report-light-mobile.png) · [Mobile dark](freqdeck/screenshots/performance/report-dark-mobile.png)

The trading dashboard and backtesting screens below are native FreqUI. The sample run used EMA crossover on BTC/USDT and ETH/USDT at 15 minutes and returned **29 simulated trades, −10.36 USDT**:

| Native trade screen | Native PnL dashboard |
| --- | --- |
| ![Native FreqUI trade screen in dry-run mode](freqdeck/screenshots/frequi-trade.png) | ![Native FreqUI profit dashboard](freqdeck/screenshots/frequi-dashboard.png) |
| **Native backtest results** | |
| ![Native FreqUI backtest results](freqdeck/screenshots/frequi-backtest.png) | |

## Operate and troubleshoot

- To update a Compose install, run `docker compose pull && docker compose up -d`. Back up the state volumes securely: the manager stores generated secrets in `secrets.json` alongside the encrypted settings. Losing the encryption key makes those settings unreadable.
- If you used the installer, run `./install.sh` again to rebuild or reprint the URLs and passwords. Keep `freqdeck/.env` private; it contains your encryption key and credentials.
- The wizard writes authenticated encrypted settings to a Docker volume. Each Freqtrade container generates its own `config.json` in memory-backed storage and restarts when settings change. Freqtrade's trade database is isolated by exchange and by live/dry mode. Do not use `docker compose down -v` unless you intend to delete the settings, trade records, and backtests.
- Inspect logs with `docker logs freqdeck-trade-1` and `docker logs freqdeck-backtest-1`. If a venue is blocked in your VPS region, choose a locally supported exchange; do not work around exchange restrictions.
- The stack uses the official `freqtradeorg/freqtrade:2026.10` image with its bundled FreqUI. If Docker Hub is rate-limited, use a trusted pull-through registry and supply the replacement image with the `FREQTRADE_IMAGE` environment variable.
- To run the FreqDeck tests locally: `python -m pip install -r freqdeck/requirements.in pytest` and `python -m pytest -q freqdeck/tests`.

## Upstream Freqtrade

![Freqtrade](https://raw.githubusercontent.com/freqtrade/freqtrade/develop/docs/assets/freqtrade_poweredby.svg)

[![Freqtrade CI](https://github.com/freqtrade/freqtrade/actions/workflows/ci.yml/badge.svg?branch=develop)](https://github.com/freqtrade/freqtrade/actions/workflows/ci.yml)
[![DOI](https://joss.theoj.org/papers/10.21105/joss.04864/status.svg)](https://doi.org/10.21105/joss.04864)
[![codecov](https://codecov.io/gh/freqtrade/freqtrade/branch/develop/graph/badge.svg?token=AD5BG3ATKI)](https://codecov.io/gh/freqtrade/freqtrade)
[![Documentation](https://readthedocs.org/projects/freqtrade/badge/)](https://www.freqtrade.io)
[![Discord Server](https://img.shields.io/badge/Freqtrade_Discord-4E4E4E?logo=discord)](https://discord.gg/p7nuUNVfP7)

Freqtrade is a free and open source crypto trading bot written in Python. It is designed to support all major exchanges and be controlled via Telegram or webUI. It contains backtesting, plotting and money management tools as well as strategy optimization by machine learning.

![freqtrade](https://raw.githubusercontent.com/freqtrade/freqtrade/develop/docs/assets/freqtrade-screenshot.png)

## Disclaimer

This software is for educational purposes only. Do not risk money which
you are afraid to lose. USE THE SOFTWARE AT YOUR OWN RISK. THE AUTHORS
AND ALL AFFILIATES ASSUME NO RESPONSIBILITY FOR YOUR TRADING RESULTS.

Always start by running a trading bot in Dry-Run and do not engage money
before you understand how it works and what profit/loss you should
expect.

We strongly recommend you to have coding and Python knowledge. Do not
hesitate to read the source code and understand the mechanism of this bot.

## Supported Exchange marketplaces

Please read the [exchange-specific notes](https://www.freqtrade.io/en/stable/exchanges/) to learn about special configurations that maybe needed for each exchange.

### Supported Spot Exchanges

- [X] [Binance](https://www.binance.com/)
- [X] [BingX](https://bingx.com/invite/0EM9RX)
- [X] [Bitget](https://www.bitget.com/)
- [X] [Bybit EU](https://bybit.eu/)
- [X] [Bybit](https://bybit.com/)
- [X] [Gate EU](https://www.gate.com/en-eu)
- [X] [Gate](https://www.gate.com/ref/6266643)
- [X] [HTX](https://www.htx.com/)
- [X] [Hyperliquid](https://hyperliquid.xyz/) (A decentralized exchange, or DEX)
- [X] [Kraken](https://kraken.com/)
- [X] [MyOKX](https://okx.com/) (OKX EEA)
- [X] [OKX](https://okx.com/)
- [ ] [potentially many others](https://github.com/ccxt/ccxt/). _(We cannot guarantee they will work)_

### Supported Futures Exchanges

- [X] [Binance](https://www.binance.com/)
- [X] [Bitget](https://www.bitget.com/)
- [X] [Bybit](https://bybit.com/)
- [X] [Gate](https://www.gate.com/ref/6266643)
- [X] [Hyperliquid](https://hyperliquid.xyz/) (A decentralized exchange, or DEX)
- [X] [Kraken](https://www.kraken.com/features/futures)
- [X] [OKX](https://okx.com/)

Please make sure to read the [exchange specific notes](https://www.freqtrade.io/en/stable/exchanges/), as well as the [trading with leverage](https://www.freqtrade.io/en/stable/leverage/) documentation before diving in.

### Community tested

Exchanges confirmed working by the community:

- [X] [Bitvavo](https://bitvavo.com/)
- [X] [Kucoin](https://www.kucoin.com/)

## Documentation

We invite you to read the bot documentation to ensure you understand how the bot is working.

Please find the complete documentation on the [freqtrade website](https://www.freqtrade.io).

## Features

- [x] **Based on Python 3.12+**: For botting on any operating system - Windows, macOS and Linux.
- [x] **Persistence**: Persistence is achieved through sqlite.
- [x] **Dry-run**: Run the bot without paying money.
- [x] **Backtesting**: Run a simulation of your buy/sell strategy.
- [x] **Strategy Optimization by machine learning**: Use machine learning to optimize your buy/sell strategy parameters with real exchange data.
- [X] **Adaptive prediction modeling**: Build a smart strategy with FreqAI that self-trains to the market via adaptive machine learning methods. [Learn more](https://www.freqtrade.io/en/stable/freqai/)
- [x] **Whitelist crypto-currencies**: Select which crypto-currency you want to trade or use dynamic whitelists.
- [x] **Blacklist crypto-currencies**: Select which crypto-currency you want to avoid.
- [x] **Builtin WebUI**: Builtin web UI to manage your bot.
- [x] **Manageable via Telegram**: Manage the bot with Telegram.
- [x] **Display profit/loss in fiat**: Display your profit/loss in fiat currency.
- [x] **Performance status report**: Provide a performance status of your current trades.

## Quick start

Please refer to the [Docker Quickstart documentation](https://www.freqtrade.io/en/stable/docker_quickstart/) on how to get started quickly.

For further (native) installation methods, please refer to the [Installation documentation page](https://www.freqtrade.io/en/stable/installation/).

## Basic Usage

### Bot commands

```
usage: freqtrade [-h] [-V]
                 {trade,create-userdir,new-config,show-config,new-strategy,download-data,convert-data,convert-trade-data,trades-to-ohlcv,list-data,backtesting,backtesting-show,backtesting-analysis,edge,hyperopt,hyperopt-list,hyperopt-show,list-exchanges,list-markets,list-pairs,list-strategies,list-hyperoptloss,list-freqaimodels,list-timeframes,show-trades,test-pairlist,convert-db,install-ui,plot-dataframe,plot-profit,webserver,strategy-updater,lookahead-analysis,recursive-analysis}
                 ...

Free, open source crypto trading bot

positional arguments:
  {trade,create-userdir,new-config,show-config,new-strategy,download-data,convert-data,convert-trade-data,trades-to-ohlcv,list-data,backtesting,backtesting-show,backtesting-analysis,edge,hyperopt,hyperopt-list,hyperopt-show,list-exchanges,list-markets,list-pairs,list-strategies,list-hyperoptloss,list-freqaimodels,list-timeframes,show-trades,test-pairlist,convert-db,install-ui,plot-dataframe,plot-profit,webserver,strategy-updater,lookahead-analysis,recursive-analysis}
    trade               Trade module.
    create-userdir      Create user-data directory.
    new-config          Create new config
    show-config         Show resolved config
    new-strategy        Create new strategy
    download-data       Download backtesting data.
    convert-data        Convert candle (OHLCV) data from one format to
                        another.
    convert-trade-data  Convert trade data from one format to another.
    trades-to-ohlcv     Convert trade data to OHLCV data.
    list-data           List downloaded data.
    backtesting         Backtesting module.
    backtesting-show    Show past Backtest results
    backtesting-analysis
                        Backtest Analysis module.
    hyperopt            Hyperopt module.
    hyperopt-list       List Hyperopt results
    hyperopt-show       Show details of Hyperopt results
    list-exchanges      Print available exchanges.
    list-markets        Print markets on exchange.
    list-pairs          Print pairs on exchange.
    list-strategies     Print available strategies.
    list-hyperoptloss   Print available hyperopt loss functions.
    list-freqaimodels   Print available freqAI models.
    list-timeframes     Print available timeframes for the exchange.
    show-trades         Show trades.
    test-pairlist       Test your pairlist configuration.
    convert-db          Migrate database to different system
    install-ui          Install FreqUI
    plot-dataframe      Plot candles with indicators.
    plot-profit         Generate plot showing profits.
    webserver           Webserver module.
    strategy-updater    updates outdated strategy files to the current version
    lookahead-analysis  Check for potential look ahead bias.
    recursive-analysis  Check for potential recursive formula issue.

options:
  -h, --help            show this help message and exit
  -V, --version         show program's version number and exit
```

### Telegram RPC commands

Telegram is not mandatory. However, this is a great way to control your bot. More details and the full command list on the [documentation](https://www.freqtrade.io/en/stable/telegram-usage/)

- `/start`: Starts the trader.
- `/stop`: Stops the trader.
- `/stopentry`: Stop entering new trades.
- `/status <trade_id>|[table]`: Lists all or specific open trades.
- `/profit [<n>]`: Lists cumulative profit from all finished trades, over the last n days.
- `/profit_long [<n>]`: Lists cumulative profit from all finished long trades, over the last n days.
- `/profit_short [<n>]`: Lists cumulative profit from all finished short trades, over the last n days.
- `/forceexit <trade_id>|all`: Instantly exits the given trade (Ignoring `minimum_roi`).
- `/fx <trade_id>|all`: Alias to `/forceexit`
- `/performance`: Show performance of each finished trade grouped by pair
- `/balance`: Show account balance per currency.
- `/daily <n>`: Shows profit or loss per day, over the last n days.
- `/help`: Show help message.
- `/version`: Show version.


## Development branches

The project is currently setup in two main branches:

- `develop` - This branch has often new features, but might also contain breaking changes. We try hard to keep this branch as stable as possible.
- `stable` - This branch contains the latest stable release. This branch is generally well tested.
- `feat/*` - These are feature branches, which are being worked on heavily. Please don't use these unless you want to test a specific feature.

## Support

### Help / Discord

For any questions not covered by the documentation or for further information about the bot, or to simply engage with like-minded individuals, we encourage you to join the Freqtrade [discord server](https://discord.gg/p7nuUNVfP7).

### [Bugs / Issues](https://github.com/freqtrade/freqtrade/issues?q=is%3Aissue)

If you discover a bug in the bot, please
[search the issue tracker](https://github.com/freqtrade/freqtrade/issues?q=is%3Aissue)
first. If it hasn't been reported, please
[create a new issue](https://github.com/freqtrade/freqtrade/issues/new/choose) and
ensure you follow the template guide so that the team can assist you as
quickly as possible.

For every [issue](https://github.com/freqtrade/freqtrade/issues/new/choose) created, kindly follow up and mark satisfaction or reminder to close issue when equilibrium ground is reached.

--Maintain github's [community policy](https://docs.github.com/en/site-policy/github-terms/github-community-code-of-conduct)--

### [Feature Requests](https://github.com/freqtrade/freqtrade/labels/enhancement)

Have you a great idea to improve the bot you want to share? Please,
first search if this feature was not [already discussed](https://github.com/freqtrade/freqtrade/labels/enhancement).
If it hasn't been requested, please
[create a new request](https://github.com/freqtrade/freqtrade/issues/new/choose)
and ensure you follow the template guide so that it does not get lost
in the bug reports.

### [Pull Requests](https://github.com/freqtrade/freqtrade/pulls)

Feel like the bot is missing a feature? We welcome your pull requests!

Please read the
[Contributing document](https://github.com/freqtrade/freqtrade/blob/develop/CONTRIBUTING.md)
to understand the requirements before sending your pull-requests.

Coding is not a necessity to contribute - maybe start with improving the documentation?
Issues labeled [good first issue](https://github.com/freqtrade/freqtrade/labels/good%20first%20issue) can be good first contributions, and will help get you familiar with the codebase.

**Note** before starting any major new feature work, *please open an issue describing what you are planning to do* or talk to us on [discord](https://discord.gg/p7nuUNVfP7) (please use the #dev channel for this). This will ensure that interested parties can give valuable feedback on the feature, and let others know that you are working on it.

**Important:** Always create your PR against the `develop` branch, not `stable`.

## Requirements

### Up-to-date clock

The clock must be accurate, synchronized to a NTP server very frequently to avoid problems with communication to the exchanges.

### Minimum hardware required

To run this bot we recommend you a cloud instance with a minimum of:

- Minimal (advised) system requirements: 2GB RAM, 1GB disk space, 2vCPU

### Software requirements

- [Python >= 3.12](http://docs.python-guide.org/en/latest/starting/installation/)
- [pip](https://pip.pypa.io/en/stable/installing/)
- [git](https://git-scm.com/book/en/v2/Getting-Started-Installing-Git)
- [TA-Lib](https://ta-lib.github.io/ta-lib-python/)
- [virtualenv](https://virtualenv.pypa.io/en/stable/installation.html) (Recommended)
- [Docker](https://www.docker.com/products/docker) (Recommended)
