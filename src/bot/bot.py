import yaml
import pandas as pd
import numpy as np
import requests
import logging
import time
from datetime import datetime, timedelta

logging.basicConfig(level=logging.DEBUG, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

BINANCE_FUTURES = 'https://fapi.binance.com/fapi/v1'
COINGECKO_BASE = 'https://api.coingecko.com/api/v3'

market_cap_cache = {}
alerts_history = {}

def get_all_futures_pairs():
    url = f'{BINANCE_FUTURES}/exchangeInfo'
    try:
        response = requests.get(url)
        response.raise_for_status()
        data = response.json()
        all_pairs = set()
        for s in data['symbols']:
            if s['status'] == 'TRADING' and s['contractType'] == 'PERPETUAL' and s['quoteAsset'] == 'USDT':
                all_pairs.add(s['symbol'])
        return all_pairs
    except Exception as e:
        logger.error(f"Error fetching futures pairs: {e}")
        return {'BTCUSDT', 'ETHUSDT'}

def load_market_pairs_from_config(config):
    raw_pairs = config['settings'].get('market_pairs', [])
    cleaned_pairs = set(p.upper().replace('/USDT', '') for p in raw_pairs if p.strip())
    return list(cleaned_pairs)

def validate_and_get_pairs(config):
    all_valid = get_all_futures_pairs()
    market_pairs = load_market_pairs_from_config(config)
    valid_market_pairs = [p for p in market_pairs if p in all_valid]
    if not valid_market_pairs:
        return sorted(list(all_valid))
    return sorted(valid_market_pairs)

def get_market_cap(symbol):
    now = time.time()
    if symbol in market_cap_cache:
        mcap, ts = market_cap_cache[symbol]
        if now - ts < 3600:
            return mcap
    coin_map = {
        '1000SHIBUSDT': 'shiba-inu',
        '1000XECUSDT': 'ecash',
        'KMNOUSDT': 'kamino-finance',
    }
    coin_id = coin_map.get(symbol, symbol.replace('USDT', '').lower())
    url = f"{COINGECKO_BASE}/simple/price?ids={coin_id}&vs_currencies=usd&include_market_cap=true"
    try:
        resp = requests.get(url, timeout=10)
        resp.raise_for_status()
        data = resp.json()
        mcap = data.get(coin_id, {}).get('usd_market_cap')
        market_cap_cache[symbol] = (mcap, now)
        return mcap
    except Exception as e:
        logger.error(f"Error fetching mcap for {symbol}: {e}")
        market_cap_cache[symbol] = (None, now)
        return None

def classify_cap(mcap):
    if mcap is None:
        return "UNKNOWN CAP"
    if mcap > 800_000_000:
        return "TOP CAP"
    elif mcap >= 200_000_000:
        return "MID CAP"
    else:
        return "LOW CAP"

def get_alert_count(pair):
    now = datetime.now()
    if pair not in alerts_history:
        alerts_history[pair] = []
    cutoff = now - timedelta(hours=24)
    alerts_history[pair] = [t for t in alerts_history[pair] if t > cutoff]
    return len(alerts_history[pair])

def fetch_klines(symbol, interval, limit=500):
    url = f'{BINANCE_FUTURES}/klines'
    params = {'symbol': symbol, 'interval': interval, 'limit': limit}
    try:
        resp = requests.get(url, params=params)
        resp.raise_for_status()
        data = resp.json()
        df = pd.DataFrame(data, columns=['ts', 'o', 'h', 'l', 'close', 'v', 'ct', 'qav', 'nt', 'tbav', 'tbqav', 'i'])
        return pd.to_numeric(df['close'])
    except Exception as e:
        logger.error(f"Error klines {symbol}: {e}")
        return pd.Series([])

def fetch_24h_stats(symbol):
    url = f'{BINANCE_FUTURES}/ticker/24hr'
    params = {'symbol': symbol}
    try:
        response = requests.get(url, params=params)
        response.raise_for_status()
        data = response.json()
        price = float(data['lastPrice'])
        change_pct = float(data['priceChangePercent'])
        volume = float(data['quoteVolume'])
        return price, change_pct, volume
    except Exception as e:
        logger.error(f"Error 24h {symbol}: {e}")
        return 0, 0, 0

def calculate_rsi(prices, period=14):
    if len(prices) < period + 1:
        return np.nan
    delta = prices.diff()
    gain = delta.where(delta > 0, 0).ewm(alpha=1/period, adjust=False).mean()
    loss = (-delta.where(delta < 0, 0)).ewm(alpha=1/period, adjust=False).mean()
    rs = gain / loss
    rsi = 100 - (100 / (1 + rs)).iloc[-1]
    return rsi

def get_rsi_emoji(rsi):
    if rsi > 90:
        return "Red Circle"
    elif rsi >= 80:
        return "Orange Circle"
    else:
        return "White Circle"

def send_telegram(token, chat_id, message_thread_id, message):
    url = f'https://api.telegram.org/bot{token}/sendMessage'
    payload = {'chat_id': chat_id, 'text': message, 'parse_mode': 'Markdown'}
    if message_thread_id:
        payload['message_thread_id'] = message_thread_id
    try:
        resp = requests.post(url, data=payload)
        resp.raise_for_status()
    except Exception as e:
        logger.error(f"Telegram error: {e}")

with open('config.yaml', 'r') as f:
    config = yaml.safe_load(f)

interval = config['settings']['update_interval']
tel_token = config['notifiers']['telegram']['token']
tel_chat = config['notifiers']['telegram']['chat_id']
tel_thread_id = config['notifiers']['telegram'].get('message_thread_id')

pairs = validate_and_get_pairs(config)
tfs = {'5m': '5m', '15m': '15m', '30m': '30m', '1h': '1h', '4h': '4h', '12h': '12h', '1d': '1d'}
last_alert = {}

while True:
    for pair in pairs:
        price, change_pct, vol = fetch_24h_stats(pair)
        if price == 0:
            continue

        status = "Rocket" if change_pct > 0 else "Chart Decreasing"
        change_emoji = "Green Circle" if change_pct > 0 else "Red Circle"
        change_str = f"{change_emoji} *{change_pct:.2f}%* (`{price * (1 - change_pct/100):.6f}`→`{price:.6f}`)"
        vol_display = vol / 1e6 if vol >= 1e6 else vol / 1e3
        vol_unit = "M" if vol >= 1e6 else "K"
        vol_str = f"*{vol_display:.2f}{vol_unit}*" if vol > 0 else "*N/A*"

        rsis = {}
        overbought_85 = overbought_80 = overbought_75 = overbought_70 = 0
        overbought_tfs_75 = []

        for tf_key, tf_int in tfs.items():
            closes = fetch_klines(pair, tf_int)
            if len(closes) > 0:
                rsi = calculate_rsi(closes)
                rsi_value = round(rsi, 1) if not np.isnan(rsi) else 50.0
                rsis[tf_key] = rsi_value
                rsis[tf_key + '_emoji'] = get_rsi_emoji(rsi_value)
                if rsi > 85: overbought_85 += 1; overbought_tfs_75.append(tf_key)
                if rsi > 80: overbought_80 += 1; overbought_tfs_75.append(tf_key)
                if rsi > 75: overbought_75 += 1; overbought_tfs_75.append(tf_key)
                if rsi > 70: overbought_70 += 1

        if overbought_85 >= 1 or overbought_80 >= 2 or overbought_75 >= 3 or overbought_70 >= 4:
            now = datetime.now()
            if pair in last_alert and (now - last_alert[pair]).seconds < 300:
                continue
            last_alert[pair] = now

            mcap = get_market_cap(pair)
            cap_str = classify_cap(mcap)
            mcap_display = round(mcap / 1e6, 2) if mcap else 'N/A'
            mcap_str = f"*{mcap_display}M*" if mcap else "*N/A*"

            count = get_alert_count(pair)
            alerts_history[pair].append(now)
            display_count = count + 1

            tf_order = ['5m', '15m', '30m', '1h', '4h', '12h', '1d']
            rsi_str_parts = []
            for tf in tf_order:
                if tf in rsis:
                    rsi_str_parts.append(f"{tf} {rsis[tf + '_emoji']}`{rsis[tf]}`")
                else:
                    rsi_str_parts.append(f"{tf} White Circle`N/A`")
            rsi_str = ' • '.join(rsi_str_parts)

            ob_str = f"Fire *OVERBOUGHT:* {', '.join(set(overbought_tfs_75))}" if overbought_tfs_75 else ""

            message = f"""
Alert *{pair}* - Giá: `{price:.6f}` | {status}

24h: {change_str}
Volume 24h: {vol_str}
*Market Cap:* {mcap_str}

*RSI:* {rsi_str}

{ob_str}

{cap_str}
Số lần báo: {display_count}
"""

            send_telegram(tel_token, tel_chat, tel_thread_id, message.strip())

        time.sleep(1)

    logger.info(f"Cycle done. Sleep {interval}s")
    time.sleep(interval)