"""Быстрое текстовое превью EPUB: читаем только OPF и нужную секцию ZIP."""

from __future__ import annotations

import posixpath
import re
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit
from xml.etree.ElementTree import ParseError
from zipfile import ZipFile

from bs4 import BeautifulSoup
from defusedxml.ElementTree import fromstring
from defusedxml.common import DefusedXmlException


def resource_path(base: str, href: str) -> str:
    url = urlsplit(href)
    if url.scheme or url.netloc or url.path.startswith(("/", "\\")):
        raise ValueError("ресурс вне EPUB")
    path = posixpath.normpath(posixpath.join(posixpath.dirname(base), unquote(url.path)))
    if path == ".." or path.startswith("../") or "\\" in path:
        raise ValueError("недопустимый путь ресурса EPUB")
    return path


@lru_cache(maxsize=64)
def _spine_items(path: str, revision: str) -> tuple[tuple[str, int, str, str], ...]:
    with ZipFile(path) as book:
        container = fromstring(book.read("META-INF/container.xml"))
        opf_path = next(el.attrib["full-path"] for el in container.iter()
                        if el.tag.endswith("}rootfile") or el.tag == "rootfile")
        opf = fromstring(book.read(opf_path))
        items = {el.attrib["id"]: el.attrib for el in opf.iter()
                 if el.tag.rsplit("}", 1)[-1] == "item"}
        sections = []
        for el in opf.iter():
            if el.tag.rsplit("}", 1)[-1] != "itemref":
                continue
            item = items[el.attrib["idref"]]
            href = resource_path(opf_path, item["href"])
            sections.append((href, book.getinfo(href).file_size, el.get("linear", "yes"),
                             item.get("media-type", "application/xhtml+xml")))
        if not sections:
            raise ValueError("в EPUB нет секций spine")
        return tuple(sections)


@lru_cache(maxsize=64)
def spine_for(path: str, revision: str) -> tuple[tuple[str, int, str], ...]:
    return tuple((href, size, linear) for href, size, linear, _ in _spine_items(path, revision))


def body_text(data: bytes, media_type: str = "application/xhtml+xml") -> str:
    """Те же узлы, что у foliate textWalker: body, без script/style и разделителей.

    XHTML сохраняет CDATA, пробелы, text/tail и границы инлайн-тегов. Для HTML
    и невалидного XHTML используем HTML5 tree builder, как fallback DOMParser
    в foliate. Комментарии и processing instructions не являются текстом.
    """
    # Zip.js TextWriter, как TextDecoder, читает UTF-8 с заменой битых байтов.
    source = data.decode("utf-8-sig", errors="replace")
    root = None
    if media_type != "text/html":
        try:
            root = fromstring(source)
            if not root.tag.startswith("{"):
                root = None  # foliate также переключает XHTML без namespace в HTML
        except (ParseError, DefusedXmlException):
            pass  # Невалидный XHTML foliate открывает как text/html.
    if root is None:
        doc = BeautifulSoup(source, "html5lib")
        for el in doc.select("script, style"):
            el.decompose()
        # У HTML template текст живёт в отдельном DocumentFragment, вне body.
        for el in doc.select("template"):
            if el.namespace == "http://www.w3.org/1999/xhtml":
                el.decompose()
        return (doc.body or doc).get_text(separator="")
    body = next((el for el in root.iter() if el.tag.rsplit("}", 1)[-1] == "body"), root)

    def texts(el):
        if el.tag.rsplit("}", 1)[-1].lower() in {"script", "style"}:
            return
        if el.text:
            yield el.text
        for child in el:
            yield from texts(child)
            if child.tail:
                yield child.tail

    return "".join(texts(body))


def spine_texts(path: str, revision: str):
    """Общий ZIP/spine reader для полного текста, без чтения картинок."""
    sections = _spine_items(path, revision)
    with ZipFile(path) as book:
        for index, (href, _, _, media_type) in enumerate(sections):
            with book.open(href) as section:
                yield {"spine": index, "text": body_text(section.read(), media_type)}


def normalized(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip().lower()


def select_spine(path: Path, sections: tuple, progress: dict) -> int:
    cfi = re.match(r"epubcfi\(/6/(\d+)(?:\[|!|/)", progress.get("locator", ""))
    if cfi:
        step = int(cfi[1])
        index = step // 2 - 1
        if step % 2 == 0 and 0 <= index < len(sections):
            return index
    anchor = normalized(progress.get("text_anchor", ""))
    if anchor:
        with ZipFile(path) as book:
            for index, (href, _, _) in enumerate(sections):
                doc = BeautifulSoup(book.read(href), "lxml")
                for el in doc.select("script, style, head"):
                    el.decompose()
                if anchor in normalized(doc.get_text()):
                    return index
    # Как у foliate: доля от суммарного размера текстовых секций, без нелинейных.
    sizes = [size if linear != "no" else 0 for _, size, linear in sections]
    target = max(0, min(1, progress.get("ratio", 0))) * sum(sizes)
    for index, size in enumerate(sizes):
        if size and target < size:
            return index
        target -= size
    return max(i for i, size in enumerate(sizes) if size) if any(sizes) else 0


_TAGS = set("p div span section article aside h1 h2 h3 h4 h5 h6 blockquote pre code "
            "kbd samp tt b strong i em u s small sub sup br hr ul ol li dl dt dd "
            "table thead tbody tfoot tr td th caption colgroup col figure figcaption "
            "img a ruby rt rp abbr cite q time mark".split())
_DROP = "script style link head iframe object embed form input button textarea select audio video source base meta template"


@lru_cache(maxsize=32)
def section_html(work_id: int, revision: str, spine: int, path: str) -> str:
    """Ключ включает work/SHA-1/spine; прогресс кэшировать нельзя."""
    href = spine_for(path, revision)[spine][0]
    with ZipFile(path) as book:
        doc = BeautifulSoup(book.read(href), "lxml")
    for el in doc.select(",".join(_DROP.split())):
        el.decompose()
    body = doc.body or doc
    for el in list(body.find_all(True)):
        if el.name not in _TAGS:
            el.unwrap()
            continue
        attrs = {key: value for key, value in el.attrs.items()
                 if key in {"id", "lang", "dir", "title", "alt", "width", "height", "colspan", "rowspan"}}
        if el.name == "img":
            try:
                src = resource_path(href, el.get("src", ""))
                attrs.update(src=f"/api/reader/{work_id}/asset?path={quote(src, safe='')}&rev={revision}",
                             loading="lazy", decoding="async")
            except ValueError:
                pass  # Внешние URL не должны инициировать запросы из превью.
        el.attrs = attrs
    return body.decode_contents()
