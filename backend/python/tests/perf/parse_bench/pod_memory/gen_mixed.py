import io
import os
import random
import sys

from PIL import Image as PI
from PIL import ImageDraw
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import Image, PageBreak, Paragraph, SimpleDocTemplate, Table

out=sys.argv[1]; rnd=random.Random(21)
W="quarterly report revenue client plan budget meeting notes total amount invoice forecast region account".split()
def img(dpi=150):
    im=PI.new("RGB",(int(5*dpi),int(4*dpi)),(240,240,240)); d=ImageDraw.Draw(im)
    for _ in range(300): x=rnd.randint(0,int(4*dpi)); y=rnd.randint(0,int(3*dpi)); d.rectangle([x,y,x+rnd.randint(1,int(dpi)),y+rnd.randint(1,int(dpi))],outline=(rnd.randint(0,255),rnd.randint(0,255),rnd.randint(0,255)))
    b=io.BytesIO(); im.save(b,"JPEG",quality=80); b.seek(0); return b
def pdf(name,pages,paras,images):
    doc=SimpleDocTemplate(os.path.join(out,name),pagesize=A4); st=getSampleStyleSheet(); el=[]
    for p in range(pages):
        el.append(Paragraph(f"Section {p+1}",st["Heading1"]))
        for _ in range(paras): el.append(Paragraph(" ".join(rnd.choice(W) for _ in range(70)),st["BodyText"]))
        if images: el.append(Image(img(),width=300,height=240))
        el.append(Table([[rnd.choice(W)]+[str(rnd.randint(1,9999)) for _ in range(4)] for _ in range(8)]))
        el.append(PageBreak())
    doc.build(el)
pdf("mix30.pdf",30,3,True); pdf("text49b.pdf",49,14,False)
