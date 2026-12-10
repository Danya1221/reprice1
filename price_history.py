"""Calendar days and supplier price observations."""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo


def price_day(zone, observed):
    if isinstance(observed, str):
        try:
            observed = datetime.fromisoformat(observed)
        except ValueError:
            return None
    elif isinstance(observed, (int, float)):
        observed = datetime.fromtimestamp(observed, timezone.utc)
    if not isinstance(observed, datetime) or observed.tzinfo is None:
        return None
    return observed.astimezone(ZoneInfo(zone)).date().isoformat()


def record_prices(state, day, source_key, label, items, observed):
    if not items:
        return
    history = state.get_price_history(day)
    source = history.setdefault(source_key, {"label": label, "offers": {}})
    changed = source["label"] != label
    source["label"] = label
    for item in items:
        offer = source["offers"].setdefault(item.key, {"title": item.title, "currency": item.currency, "prices": []})
        prices = offer["prices"]
        price = format(item.price.normalize(), "f")
        if not prices or prices[-1]["price"] != price:
            prices.append({"price": price, "observed": observed})
            changed = True
    if changed:
        state.save_price_history(day, history)
