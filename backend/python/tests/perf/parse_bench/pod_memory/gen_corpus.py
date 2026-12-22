import os
import random
import sys

from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table

out=sys.argv[1]; rnd=random.Random(11)
W="quarterly report revenue client plan budget meeting notes total amount invoice forecast region account".split()
def pdf(name,pages):
    doc=SimpleDocTemplate(os.path.join(out,name),pagesize=A4); st=getSampleStyleSheet(); el=[]
    for p in range(pages):
        el.append(Paragraph(f"Section {p+1}",st["Heading1"]))
        for _ in range(3): el.append(Paragraph(" ".join(rnd.choice(W) for _ in range(70)),st["BodyText"]))
        el.append(Spacer(1,8))
        el.append(Table([[rnd.choice(W)]+[str(rnd.randint(1,9999)) for _ in range(4)] for _ in range(8)]))
        el.append(PageBreak())
    doc.build(el)
for n in (10,30,31,49): pdf(f"text{n}.pdf",n)
import docx
import openpyxl

d=docx.Document()
for _ in range(200): d.add_paragraph(" ".join(rnd.choice(W) for _ in range(60)))
d.save(os.path.join(out,"doc.docx"))
wb=openpyxl.Workbook(); ws=wb.active
for _ in range(3000): ws.append([rnd.randint(1,10**6) for _ in range(12)])
wb.save(os.path.join(out,"sheet.xlsx"))
