"""Нелинеаризованный PDF с описаниями страниц между изображениями."""
import random
import zlib


def sample_pdf(count=48, heavy=False):
    # Две ветви, как у книг с многоуровневым деревом. checkLastPage в pdf.js
    # проверяет последнюю страницу всегда. getPageIndex для предпоследней
    # отдельно затребует ВСЮ первую ветвь, что и должен обнаруживать тест.
    branch = 8 + count * 3
    last = 8 + (count - 1) * 3
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R /Outlines 3 0 R >>",
        f"<< /Type /Pages /MediaBox [0 0 600 800] /Kids [{branch} 0 R {last} 0 R] /Count {count} >>".encode(),
        b"<< /Type /Outlines /First 4 0 R /Last 4 0 R /Count 2 >>",
        (f"<< /Title (Penultimate) /Parent 3 0 R /Dest [{last-3} 0 R /Fit] "
         "/First 5 0 R /Last 5 0 R /Count 1 >>").encode(),
        b"<< /Title (Second) /Parent 4 0 R /Dest [11 0 R /Fit] >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Type /Annot /Subtype /Link /Rect [10 10 100 30] /A << /S /URI /URI (https://example.org/) >> >>",
    ]
    rng = random.Random(3712)
    for i in range(count):
        extra = "/CropBox [10 20 580 820] /Rotate 90" if i == 1 else ""
        link = f"{branch+1} 0 R" if i == 0 else ""
        stream = (f"q 200 0 0 200 40 40 cm /Im0 Do Q BT /F1 14 Tf 50 500 Td (Page {i+1}) Tj ET").encode()
        encoding = b""
        if heavy and i == 0:
            # Много векторных примитивов, но компактный файл. Задержку даёт
            # настоящий рендер pdf.js, сеть и таймеры не подменяем.
            grid = b"".join(f"{x} {y} 1 1 re f\n".encode()
                            for y in range(260, 460, 2) for x in range(40, 540, 2))
            stream = zlib.compress(stream + b"\n" + grid * 5)
            encoding = b"/Filter /FlateDecode "
        image = rng.randbytes(256 * 256 * 3)
        objects.extend([
            (f"<< /Type /Page /Parent {branch if i < count-1 else 2} 0 R {extra} /Contents {9+i*3} 0 R /Annots [7 0 R {link}] "
             f"/Resources << /Font << /F1 6 0 R >> /XObject << /Im0 {10+i*3} 0 R >> >> >>").encode(),
            b"<< " + encoding + b"/Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
            b"<< /Type /XObject /Subtype /Image /Width 256 /Height 256 /ColorSpace /DeviceRGB "
            b"/BitsPerComponent 8 /Length %d >>\nstream\n" % len(image) + image + b"\nendstream",
        ])
    objects.append(("<< /Type /Pages /Parent 2 0 R /Kids ["
                    + " ".join(f"{8+3*i} 0 R" for i in range(count-1)) + f"] /Count {count-1} >>").encode())
    objects.append(b"<< /Type /Annot /Subtype /Link /Rect [20 50 100 80] /Dest [11 0 R /Fit] >>")
    data = bytearray(b"%PDF-1.7\n")
    offsets = []
    for n, obj in enumerate(objects, 1):
        offsets.append(len(data))
        data.extend(f"{n} 0 obj\n".encode() + obj + b"\nendobj\n")
    start = len(data)
    data.extend(f"xref\n0 {len(objects)+1}\n0000000000 65535 f \n".encode())
    data.extend(b"".join(f"{n:010} 00000 n \n".encode() for n in offsets))
    data.extend(f"trailer\n<< /Root 1 0 R /Size {len(objects)+1} >>\nstartxref\n{start}\n%%EOF\n".encode())
    return bytes(data)
