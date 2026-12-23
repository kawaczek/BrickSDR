# -*- coding: utf-8 -*-
"""BrickSDR — TPMS tire-pressure decoder 433.92 MHz.

Car tire sensors wake up when the wheels turn (and chirp now and
then when parked).  rtl_433 decodes the common FSK/ASK families —
Schrader, Toyota, Ford, Renault, Citroen, Hyundai, Porsche,
Jansite and more.  This screen runs rtl_433 restricted to the
TPMS protocol numbers of the bundled rtl_433 22.11 (verified with
`rtl_433 -R help` on the Brick; the explicit list also enables
Jansite TY02S, which is off by default), so other 433 MHz traffic
cannot fake a tire sensor.  Sensor id, pressure and temperature
land in the frame list and the daily logs/tpms-*.jsonl.
"""
from .decoder433 import Rtl433Engine

# rtl_433 22.11 protocol numbers whose name contains TPMS
TPMS_PROTOCOLS = (
    59,    # Steelmate TPMS
    60,    # Schrader TPMS
    82,    # Citroen TPMS
    88,    # Toyota TPMS
    89,    # Ford TPMS
    90,    # Renault TPMS
    95,    # Schrader TPMS EG53MA4
    110,   # PMV-107J (Toyota) TPMS
    123,   # Jansite TPMS TY02S (off by default)
    140,   # Elantra2012 TPMS
    156,   # Abarth 124 Spider TPMS
    168,   # Schrader TPMS SMD3MA4 (Subaru)
    180,   # Jansite TPMS Solar
    186,   # Hyundai TPMS (VDO)
    201,   # Unbranded SolarTPMS for trucks
    203,   # Porsche Boxster/Cayman TPMS
    208,   # AVE TPMS
    212,   # Renault 0435R TPMS
)


def _is_tpms(model, data):
    return "tpms" in (model or "").lower() or \
        any(k.startswith("pressure") for k in data)


class TpmsDecoder(Rtl433Engine):
    """TPMS-only view of the 433 MHz band (ext-decoder interface)."""

    def __init__(self):
        super().__init__("tpms", accept=_is_tpms,
                         protocols=TPMS_PROTOCOLS)

    def status_text(self):
        return "%d sensors" % len(self.devices)
