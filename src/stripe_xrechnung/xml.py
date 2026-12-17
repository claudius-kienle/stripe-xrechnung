"""Renders an EN 16931 data dict as XRechnung XML (CII or UBL) with factur-x."""

from __future__ import annotations

import copy
from typing import Any, Literal

from facturx.facturx import xml_check_xsd
from facturx.generate_xml import generate_xml
from lxml import etree

from .convert import FACTURX_EN16931_BT_24, XRECHNUNG_BT_24

_NS = {
    "rsm": "urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100",
    "ram": "urn:un:unece:uncefact:data:standard:ReusableAggregateBusinessInformationEntity:100",
    "cbc": "urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2",
}


def render_xml(data: dict[str, Any], syntax: Literal["cii", "ubl"] = "cii") -> bytes:
    """Returns the XRechnung XML. The XML schema is checked; the business rules are checked by the KoSIT validator
    in the tests (see ``kosit.py``)."""
    data = copy.deepcopy(data)
    data["BT-24"] = FACTURX_EN16931_BT_24
    flavor = "factur-x" if syntax == "cii" else "ubl-2.1"
    xml = generate_xml(data, flavor=flavor, level="en16931", check_xsd=False, check_schematron=False)
    root = etree.fromstring(xml.encode() if isinstance(xml, str) else xml)
    _remove_nil(root)
    _set_specification_identifier(root, syntax)
    if syntax == "cii":
        xml_check_xsd(root, flavor="factur-x", level="en16931")
    else:
        xml_check_xsd(root, flavor="ubl-2.1-creditnote" if etree.QName(root).localname == "CreditNote"
                      else "ubl-2.1-invoice")
    return etree.tostring(root, xml_declaration=True, encoding="UTF-8", pretty_print=True)


_XSI_NIL = "{http://www.w3.org/2001/XMLSchema-instance}nil"


def _remove_nil(root: etree._Element) -> None:
    """lxml.objectify marks empty elements as xsi:nil, e.g. an empty ApplicableHeaderTradeDelivery, which the schema
    does not allow. An empty element is valid there."""
    for element in root.iter():
        element.attrib.pop(_XSI_NIL, None)
    etree.cleanup_namespaces(root)


def _set_specification_identifier(root: etree._Element, syntax: str) -> None:
    """factur-x writes the plain EN 16931 identifier; XRechnung requires its own (BR-DE-21)."""
    if syntax == "cii":
        path = "rsm:ExchangedDocumentContext/ram:GuidelineSpecifiedDocumentContextParameter/ram:ID"
    else:
        path = "cbc:CustomizationID"
    nodes = root.xpath(path, namespaces=_NS)
    if len(nodes) != 1 or nodes[0].text != FACTURX_EN16931_BT_24:
        raise RuntimeError("unexpected factur-x output: specification identifier not found")
    nodes[0].text = XRECHNUNG_BT_24
