"""只读数据接口。统一 UTC 时间，保留各来源的原始计量单位。"""
from __future__ import annotations

import hashlib
import hmac
import math
import re
from datetime import date, datetime, time, timedelta, timezone
from urllib.parse import urlencode

import httpx

from ..config import ChainAssetCfg

NANSEN = "https://api.nansen.ai/api/v1/tgm"
BINANCE_MARGIN = "https://api.binance.com/sapi/v1/margin/interestRateHistory"
BINANCE_ASSET_CATALOG = "https://api.binance.com/sapi/v1/capital/config/getall"
HOLDER_LABELS = ("exchange", "liquidity pool", "raydium", "meteora", "orca pool",
                 "bridge", "vesting", "locked", "burn", "treasury")
_EVM_NETWORKS = {"ETH": "ethereum", "BSC": "bnb", "ARBITRUM": "arbitrum", "BASE": "base",
                 "OPTIMISM": "optimism", "MATIC": "polygon", "AVAXC": "avalanche", "LINEA": "linea",
                 "MANTLE": "mantle"}
_OTHER_NETWORKS = {
    "SOL": ("solana", r"[1-9A-HJ-NP-Za-km-z]{32,44}"),
    "TRX": ("tron", r"T[1-9A-HJ-NP-Za-km-z]{33}"),
    "TON": ("ton", r"(?:EQ|UQ)[A-Za-z0-9_-]{46}"),
}
_EVM_ADDRESS = r"0x[0-9a-f]{40}"


def utc(value: str) -> datetime:
    stamp = datetime.fromisoformat(value)
    return stamp.astimezone(timezone.utc) if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def midnight(day: date) -> datetime:
    return datetime.combine(day, time.min, tzinfo=timezone.utc)


def number(value) -> float | None:
    try:
        parsed = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return parsed if math.isfinite(parsed) else None


def exchange_flows(client: httpx.Client, key: str, asset: ChainAssetCfg, start: date, end: date) -> list[dict]:
    request = {"chain": asset.chain, "token_address": asset.address, "label": "exchange",
               "date": {"from": midnight(start).isoformat(),
                        "to": midnight(end + timedelta(days=1)).isoformat()},
               "order_by": [{"field": "date", "direction": "ASC"}]}
    buckets: dict[date, dict] = {}
    for page in range(1, 5):
        request["pagination"] = {"page": page, "per_page": 1000}
        response = client.post(f"{NANSEN}/flows", headers={"apiKey": key}, json=request)
        response.raise_for_status()
        body = response.json()
        for row in body["data"]:
            if row.get("is_complete") is not True or not row.get("bucket_end"):
                continue
            opened, closed = utc(row["date"]), utc(row["bucket_end"])
            day = opened.date()
            inflow = number(row.get("total_inflows_amount"))
            outflow = number(row.get("total_outflows_amount"))
            balance = number(row.get("token_amount"))
            if (not start <= day <= end or closed > midnight(day + timedelta(days=1))
                    or closed <= opened or inflow is None or inflow < 0
                    or outflow is None or balance is None or balance < 0):
                continue
            bucket = buckets.setdefault(day, {"next": midnight(day), "valid": True, "inflow": 0.0, "outflow": 0.0})
            bucket["valid"] &= opened == bucket["next"]
            bucket["next"] = closed
            bucket["inflow"] += inflow
            bucket["outflow"] += abs(outflow)
            bucket["balance"] = balance
        if body["pagination"]["is_last_page"]:
            break
    else:
        raise ValueError("Nansen 充提记录分页未完整返回")
    return [{"date": day.isoformat(), "inflow_tokens": b["inflow"], "outflow_tokens": b["outflow"],
             "balance_tokens": b["balance"]} for day, b in sorted(buckets.items())
            if b["valid"] and b["next"] == midnight(day + timedelta(days=1))]


def top_holders(client: httpx.Client, key: str, asset: ChainAssetCfg) -> float | None:
    """汇总 Nansen 返回的持仓比例，单位为 0 到 1。"""
    excluded = {address.lower() if address.startswith("0x") else address for address in asset.excluded_holders}
    seen = set()
    shares = []
    for page in range(1, 4):
        response = client.post(f"{NANSEN}/holders", headers={"apiKey": key}, json={
            "chain": asset.chain, "token_address": asset.address, "label_type": "all_holders",
            "aggregate_by_entity": False, "pagination": {"page": page, "per_page": 100},
            "order_by": [{"field": "token_amount", "direction": "DESC"}],
        })
        response.raise_for_status()
        body = response.json()
        for row in body["data"]:
            address = row.get("address")
            if address and address.startswith("0x"):
                address = address.lower()
            label = (row.get("address_label") or "").lower()
            fraction = number(row.get("ownership_percentage"))
            if (not address or address in excluded or address in seen or any(s in label for s in HOLDER_LABELS)
                    or fraction is None or not 0 < fraction <= 1):
                continue
            seen.add(address)
            shares.append(fraction)
            if len(shares) == 10:
                total = sum(shares)
                return total if total <= 1 else None
        if body["pagination"]["is_last_page"]:
            break
    return None


def _binance_signed_get(client: httpx.Client, url: str, key: str, secret: str, params: dict):
    query = urlencode({**params, "timestamp": int(datetime.now(timezone.utc).timestamp() * 1000)})
    signature = hmac.new(secret.encode(), query.encode(), hashlib.sha256).hexdigest()
    response = client.get(f"{url}?{query}&signature={signature}", headers={"X-MBX-APIKEY": key})
    response.raise_for_status()
    return response.json()


def binance_asset_catalog(client: httpx.Client, key: str, secret: str) -> dict[str, list[dict]]:
    """只保留币种、公开网络地址和网络启用状态。"""
    data = _binance_signed_get(client, BINANCE_ASSET_CATALOG, key, secret, {})
    if not isinstance(data, list):
        raise ValueError("Binance 资产目录格式不正确")
    catalog: dict[str, list[dict]] = {}
    for asset in data:
        if not isinstance(asset, dict):
            continue
        symbol = asset.get("coin")
        networks = asset.get("networkList")
        if not isinstance(symbol, str) or not re.fullmatch(r"[A-Z0-9]{1,24}", symbol) or not isinstance(networks, list):
            continue
        entries = catalog.setdefault(symbol, [])
        for entry in networks:
            if not isinstance(entry, dict):
                entries.append({"network": "UNKNOWN", "address": ""})
                continue
            network = str(entry.get("network") or "").strip().upper()
            raw_address = entry.get("contractAddress")
            address = raw_address.strip() if isinstance(raw_address, str) else ""
            if network in _EVM_NETWORKS:
                address = address.lower()
            if not re.fullmatch(r"[A-Z0-9_-]{1,32}", network):
                network = "UNKNOWN"
            entries.append({"network": network, "address": address, "is_default": entry.get("isDefault") is True,
                            "transfers_enabled": entry.get("depositEnable") is True and entry.get("withdrawEnable") is True})
    return catalog


def _asset_on_network(network: str, address: str) -> ChainAssetCfg | None:
    chain, pattern = (_EVM_NETWORKS[network], _EVM_ADDRESS) if network in _EVM_NETWORKS else _OTHER_NETWORKS.get(
        network, ("", ""))
    if chain and re.fullmatch(pattern, address) and address != "0x" + "0" * 40:
        return ChainAssetCfg(chain=chain, address=address)
    return None


def resolve_binance_asset(networks: list[dict]) -> tuple[ChainAssetCfg | None, dict]:
    networks_by_address: dict[tuple[str, str], list[dict]] = {}
    for entry in networks:
        networks_by_address.setdefault((entry["network"], entry["address"]), []).append(entry)
    details = {"networks": ", ".join(sorted({network for network, _ in networks_by_address}))}
    valid = {key: asset for key in networks_by_address if (asset := _asset_on_network(*key)) is not None}
    if not valid:
        if not networks_by_address:
            status = "待确认：Binance 无此币种网络信息"
        elif not any(address for _, address in networks_by_address):
            status = "待确认：Binance 未提供代币地址"
        else:
            status = "待确认：网络暂不支持或代币地址格式不符"
        return None, {**details, "status": status}
    if len(valid) > 1 and len({network for network, _ in valid}) == 1:
        return None, {**details, "status": "待确认：同一网络有多个合约地址"}
    defaults = [key for key in valid if any(row.get("is_default") for row in networks_by_address[key])]
    open_networks = [key for key in valid if any(row.get("transfers_enabled") for row in networks_by_address[key])]
    if len(networks_by_address) == 1:
        selected, method = next(iter(valid)), "唯一网络"
    elif len(defaults) == 1:
        selected, method = defaults[0], "多链 · Binance 默认网络"
    elif len(valid) == 1:
        selected, method = next(iter(valid)), "多链 · 唯一可查询网络"
    elif len(open_networks) == 1:
        selected, method = open_networks[0], "多链 · 唯一开放充提网络"
    else:
        return None, {**details, "status": "待确认：多个可查询网络缺少明确优先项"}
    network, _ = selected
    if sum(key[0] == network and bool(key[1]) for key in networks_by_address) > 1:
        return None, {**details, "status": "待确认：所选网络有多个合约地址"}
    return valid[selected], {**details, "status": "已确认", "network": network, "method": method}


def margin_rates(client: httpx.Client, key: str, secret: str, token: str, vip: int, as_of: date) -> list[dict]:
    params = {
        "asset": token, "vipLevel": vip, "startTime": int(midnight(as_of - timedelta(days=29)).timestamp() * 1000),
        "endTime": int(midnight(as_of + timedelta(days=1)).timestamp() * 1000) - 1,
    }
    rows = {}
    for row in _binance_signed_get(client, BINANCE_MARGIN, key, secret, params):
        if row.get("asset") != token or row.get("vipLevel") != vip:
            continue
        rate = number(row.get("dailyInterestRate"))
        stamp = datetime.fromtimestamp(int(row["timestamp"]) / 1000, timezone.utc)
        if rate is not None and rate >= 0 and as_of - timedelta(days=29) <= stamp.date() <= as_of:
            rows[stamp] = rate
    return [{"date": stamp.date().isoformat(), "rate_pct": value * 365 * 100,
             "daily_rate_pct": value * 100} for stamp, value in sorted(rows.items())]
