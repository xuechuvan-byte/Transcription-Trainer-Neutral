"""Guideline-based descriptions of two transcripts, not instructions to alter them."""
import csv,io,re
from collections import Counter,defaultdict
from rapidfuzz.distance import LCSseq
from engine.alignment import LEX,tokenize,AlignmentProblem,MAX_CHARS,MAX_WINDOW_CELLS
from engine.summary_ui import prepare

SECTIONS=("删去","保留","规范化","疑似听辨差异","其他变化")
ZH={"啥样":"什么样","啥":"什么","干嘛":"干什么","咋样":"怎么样","不老少":"不少","自打":"自从","聊天儿":"聊天","干活儿":"干活"}
EN={"gotcha":"got you","gonna":"going to","wanna":"want to","'cause":"because","cause":"because",
    "yeah":"yes","yep":"yes","yap":"yes","yup":"yes","mm hmm":"yes","alright":"all right","ok":"okay"}
NUM=dict(zip("zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen twenty".split(),map(str,range(21))))
NUM.update(dict(zip("thirty forty fifty sixty seventy eighty ninety".split(),map(str,range(30,100,10)))))
NUM.update(dict(zip("零一二三四五六七八九十",map(str,range(11)))))
FILL={"um","uh","uhm","erm","hmm","呃","额","唔"}
RESP={"yeah","yup","yep","yes","mm","mm hmm","okay","ok","对","嗯","好","嗯哼","是的"}
CONJ={"and","so","but","or","yet","还有","然后","所以","但是","而且"}
HABIT={"you know","like","i mean","kind of","sort of","well","这个","那个","就是","就是说","你知道","有点","哦","啊"}
SOUND=re.compile(r"\[(?:\d+:\d+:\d+|[a-z][a-z ’'\-]*(?:\d+:\d+:\d+)?)\]",re.I)
KEEP=re.compile(r"(?i)\b(?:you know|i mean|kind of|sort of|et cetera|oh my god|oh dear|oh boy|oh my|oh|yeah|yes|okay|so|and|but|like|well|no|um|uh|"
                r"[a-z]+['’](?:t|s|ve|d|ll|re|m|all))\b|我的天哪|哦，天哪|哦，不会吧|就是说|你知道|这个|那个|有点|所以|然后|但是|是的|嗯哼|嗯|对|好|呃|啊|哦")
EMPH=re.compile(r"(?i)\b(very|really|no|so|never|big|much|extremely)(?:[ ,，]+\1\b)+|(?:非常){2,}|不{2,}|真的真的|很很")
def norm(s):
    return " ".join(s.casefold().replace("’","'").split())
def phrase(seq):
    text=" ".join(t.norm for t in seq)
    return re.sub(r"(?<=[一-鿿]) (?=[一-鿿])","",text)

def clean_tokens(text):
    masked=prepare(text)[0]
    masked=SOUND.sub(lambda m:" "*len(m.group()),masked)
    return masked,[t for t in tokenize(masked)[0] if t.kind in LEX]

def context(text,span):
    a,b=span
    pre=text[max(0,a-50):a].split("\n")[-1]
    post=text[b:b+50].split("\n")[0]
    if len(pre)==50 and " " in pre:pre=pre.partition(" ")[2]
    if len(post)==50 and " " in post:post=post.rpartition(" ")[0]
    return re.sub(r"\s+"," ",pre+"【"+(text[a:b] or "∅")+"】"+post).strip()

def classify(a,b,i,j,k,l,full,clean):
    p,q=phrase(a[i:j]),phrase(b[k:l])
    left=phrase(a[max(0,i-6):i]);right=phrase(a[j:j+6])
    if p and q:
        if ZH.get(p)==q:return "规范化","中文俚语／儿化"
        if EN.get(p)==q and (p!="cause" or full[a[i].start-1:a[i].start] in ("'","’")):
            return "规范化","肯定词 → Yes" if q=="yes" else "英文口语／拼写"
        if q=="yes" and re.match(r"^(yeah|yep|yup|yap|mm hmm) (so|uh|um)$",p):return "规范化","肯定词并伴随删减"
        n=re.sub(r"(?: percent| per cent)$","",p)
        if NUM.get(n)==q and (n==p or clean[b[l-1].end:].lstrip().startswith("%")):return "规范化","数字／百分比写法"
        if len(p.split())==len(q.split())==1 and re.match(r"^[a-z]+$",p) and q in (p+"s",p+"ed",p+"ing"):
            return "疑似听辨差异","词形变化（需听音）"
        return "疑似听辨差异","词义、拼写或混合替换（未定因）"
    if q:return "其他变化","人工稿新增正文"
    if p in FILL or all(w.norm in FILL for w in a[i:j]):return "删去","填充音"
    if p in RESP:return "删去","应答／附和表达"
    if p in CONJ:return "删去","连接词"
    if p in HABIT:return "删去","口头表达"
    if re.search(r"\b(?:i mean|sorry|rather)\b|不对|我是说",p):return "删去","自我修正线索"
    if i<j and (full[a[j-1].end:a[j-1].end+1]=="-" and full[a[j-1].end:a[j-1].end+2]!="--"):return "删去","结巴／中断线索"
    if len(set(t.norm for t in a[i:j]))==1 and ((i and a[i-1].norm==a[i].norm) or (j<len(a) and a[j].norm==a[i].norm)):
        return "删去","相邻重复词"
    if p and (left.endswith(" "+p) or left==p or right.startswith(p+" ") or right==p):return "删去","相邻重复短语"
    if any(w.norm in FILL for w in a[i:j]):return "删去","含填充音的组合片段"
    return "删去","其他删减（不推断原因）"

def compare(full,clean):
    if max(len(full),len(clean))>MAX_CHARS:raise AlignmentProblem("文本超过单稿上限。")
    fa,a=clean_tokens(full);fb,b=clean_tokens(clean)
    from engine.alignment import _equal_lex,MAX_TOTAL_CELLS
    rows=[];matches={}
    def span(seq,start,end,text):
        lo=seq[start].start if start<len(seq) else len(text)
        return lo,seq[end-1].end if end>start else lo
    def add(section,label,s,t):
        rows.append(dict(section=section,label=label,before=full[s[0]:s[1]],after=clean[t[0]:t[1]],
                         source=s,target=t,full=context(full,s),clean=context(clean,t)))
    gaps=[];u=v=0
    left,right=[t.norm for t in a],[t.norm for t in b]
    if len(a)*len(b)>MAX_WINDOW_CELLS:
        pairs=_equal_lex(left,right,[MAX_TOTAL_CELLS],12)
    else:
        pairs=((op.src_start+m,op.dest_start+m) for op in LCSseq.opcodes(left,right) if op.tag=="equal" for m in range(op.src_end-op.src_start))
    for i,j in pairs:
        if (u,v)!=(i,j):gaps.append((u,i,v,j))
        matches[j]=i
        u,v=i+1,j+1
    if u!=len(a) or v!=len(b):gaps.append((u,len(a),v,len(b)))
    for i,j,k,l in gaps:
        s=span(a,i,j,full);t=span(b,k,l,clean)
        if any("\n" in text[x:y] or text[x:y]!=mask[x:y] for text,mask,(x,y) in ((full,fa,s),(clean,fb,t))):
            add("其他变化","跨段或含标记的复杂对齐",s,t);continue
        # A Chinese suffix may be aligned to an empty gap; recover the whole attested expression.
        if i<j and k==l and a[i].raw=="儿" and j==i+1 and i>=2 and k>=2:
            word=full[a[i-2].start:a[i].end]
            if ZH.get(word)==clean[b[k-2].start:b[k-1].end]:
                add("规范化","中文俚语／儿化",(a[i-2].start,a[i].end),(b[k-2].start,b[k-1].end));continue
        if i<j and l>k:
            recovered=False
            for original,target in ZH.items():
                for offset in range(len(original)):
                    x=s[0]-offset;y=t[0]-offset
                    if x>=0 and y>=0 and full.startswith(original,x) and clean.startswith(target,y) and s[1]<=x+len(original) and t[1]<=y+len(target):
                        add("规范化","中文俚语／儿化",(x,x+len(original)),(y,y+len(target)));recovered=True;break
                if recovered:break
            if recovered:continue
        section,label=classify(a,b,i,j,k,l,full,clean)
        if label=="数字／百分比写法" and clean[t[1]:t[1]+1]=="%":t=(t[0],t[1]+1)
        add(section,label,s,t)
    starts={x.start:i for i,x in enumerate(b)};ends={x.end:i for i,x in enumerate(b)}
    occupied=set()
    for pattern in (EMPH,KEEP):
        for m in pattern.finditer(fb):
            k=starts.get(m.start());l=ends.get(m.end())
            if k is None or l is None or any(n in occupied or n not in matches for n in range(k,l+1)):continue
            i,j=matches[k],matches[l]
            if j-i!=l-k or "\n" in fa[a[i].start:a[j].end]:continue
            p=norm(m.group())
            if pattern is EMPH:label="强调性重复线索"
            elif p in CONJ:label="程度／逻辑连接表达"
            elif p in RESP or p=="no":label="应答／否定表达"
            elif p.startswith("oh") or p in ("我的天哪","哦，天哪","哦，不会吧"):label="感叹表达"
            elif "'" in p:label="英文缩写保护"
            elif p=="et cetera":label="列举结尾保护"
            elif p in FILL:label="保留的语气音"
            else:label="有语义可能的口头表达"
            add("保留",label,(a[i].start,a[j].end),m.span());occupied.update(range(k,l+1))
    return sorted(rows,key=lambda x:x["source"])

def grouped(rows):
    result=defaultdict(list)
    for r in rows:
        result[(r["section"],r["label"],norm(r["before"]),norm(r["after"]))].append(r)
    return sorted(result.values(),key=lambda group:(-len(group),group[0]["source"]))

def markdown(rows,task=1):
    lines=[f"# 任务 {task} · Clean 处理摘要","","以人工最终稿为答案；AI Full 只作对照。按词／字对齐，标点、说话人及声音标记不计作正文词。"
           "保留只统计两边共同出现的重点表达。听辨候选未听音，不是错误结论。标记【∅】表示该处无对应正文。"]
    for section in SECTIONS:
        chosen=[r for r in rows if r["section"]==section]
        lines+=["",f"## {section} · {len(chosen)} 处"]
        for label,count in Counter(r["label"] for r in chosen).most_common():
            groups=grouped([r for r in chosen if r["label"]==label])
            lines+=["",f"### {label} · {count} 处",""]
            for group in groups:
                first=group[0]
                lines.append(f"- {first['before'] or '∅'} → {first['after'] or '∅'}：{len(group)} 次".replace("\n"," "))
            lines+=["","上下文示例（按不同表达选取，最多 3 组）",""]
            for group in groups[:3]:
                item=group[0];lines+=["    AI："+item["full"],"    人工："+item["clean"],""]
    return "\n".join(lines)

def table(rows):
    f=io.StringIO(newline="")
    w=csv.writer(f);w.writerow(["处理","分类","AI Full","人工稿","AI 上下文","人工上下文","原文起点","人工稿起点"])
    for r in rows:
        vals=[r[k] for k in ("section","label","before","after","full","clean")]
        w.writerow([("'"+x if x.lstrip().startswith(("=","+","-","@")) else x) for x in vals]+[r["source"][0],r["target"][0]])
    return f.getvalue().encode("utf-8-sig")