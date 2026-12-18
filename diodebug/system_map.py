"""Unverified label hints for bounded interface scheduling."""

import re


def label_kind(label):
    name = label.upper()
    if re.fullmatch(r"(?:[ADP]?GND|[AD]?VSS)(?:[_-]?\d+)?", name):
        return "return_label"
    if re.match(r"^(?:VREF|REF(?:\d|[_-]))", name):
        return "reference_label"
    if re.match(
        r"^(?:[+-]\d+(?:[.,]\d+)?(?:V)?(?:$|[_-])|\d+V\d*(?:$|[_-])|(?:[AD]?VDD|VCC|VIN|VOUT|VBUS|VBATT?|VSUPPLY)(?:$|[_-]|\d))",
        name,
    ):
        return "supply_label"
    return None


def interface_hint(label):
    name = label.upper().replace("\\", "")
    if re.search(r"(?:^|[_-])(?:MOSI|MISO|SCK|SCLK|SPI\d*)(?:$|[_-])", name):
        return "spi_label"
    if re.search(r"(?:^|[_-])CAN\d*(?:$|[_-])", name):
        return "can_label"
    if re.search(r"(?:^|[_-])(?:SDA|SCL|I2C\d*)(?:$|[_-])", name):
        return "i2c_label"
    if re.search(r"(?:^|[_-])USB\d*(?:$|[_-])", name):
        return "usb_label"
    if re.search(r"(?:^|[_-])(?:UART\d*|TXD|RXD)(?:$|[_-])", name):
        return "uart_label"
    if re.search(r"(?:[_-][PN]|[+-])$", name):
        return "polarity_label_only"
    return None
