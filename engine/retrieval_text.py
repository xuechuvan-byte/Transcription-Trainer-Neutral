"""Text-only query cues and bilingual search tokens. Cues are not deletion decisions."""
from __future__ import annotations

import hashlib
import re
import unicodedata
from collections import Counter

HAN=r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U000323af]"
WORD=r"[A-Za-zÀ-ɏ0-9]+(?:['’][A-Za-zÀ-ɏ0-9]+)*"
PARTS=re.compile(f"{HAN}+|{WORD}")
EN=re.compile(WORD)
STOP={"a","an","the","to","is","of","in","i","it","we","you","and","that","for","on","was","at","my","this","are","do","be"}
FILLER=re.compile(r"\b(?:um|uh|erm|uhm|hmm|ah|er)\b|嗯|呃|唔",re.I)
HABIT=re.compile(r"\byou\s+know\b|\bi\s+mean\b|\b(?:kind|sort)\s+of\b|那个|就是说|怎么说|然后呢",re.I)
AFFIRM=re.compile(r"\b(?:yeah|yes|yep|uh-huh)\b|是的|对的",re.I)
REPAIR=re.compile(r"\b(?:sorry|I mean|rather|no,? wait|correction)\b|不对|我是说|更正|应该是",re.I)
START=re.compile(r"(?:^|(?<=[.!?。！？\n]))\s*(?P<cue>\b(?:well|so|and|but)\b|其实|就是)",re.I)
REPEAT=re.compile(r"\b(?P<word>[A-Za-zÀ-ɏ]+)(?:\s*[,，、]\s*|[ \t]+)(?P=word)\b|(?P<cjk>"+HAN+r")[，、 ]?(?P=cjk)",re.I)
STUTTER=re.compile(r"\b(?P<lead>[A-Za-z]{1,3})[-‐‑](?P=lead)[A-Za-z]*\b|(?P<han>"+HAN+r")[-‐‑](?P=han)",re.I)
EMPHATIC={"very","really","so","never","too","很","太","真"}
CUE_ZH={"filler":"填充词","habit":"口头禅/固定表达","repeat":"重复词","stutter":"结巴线索","false_start":"起句话语",
        "repair":"自我修正","affirmation":"肯定词","other":"其他表达"}
CUE_CATEGORIES={"filler":{"filler"},"habit":{"habit","meaningful_habit"},"repeat":{"repeat","emphasis"},
                "stutter":{"stutter"},"false_start":{"false_start"},"repair":{"self_repair"},"affirmation":{"affirmation"}}


def norm(text):
    return " ".join(unicodedata.normalize("NFKC",text).casefold().replace("’","'").split())


def language(text):
    han=bool(re.search(HAN,text)); english=bool(re.search(r"[A-Za-zÀ-ɏ]",text))
    return "zh-en" if han and english else "zh" if han else "en" if english else "unknown"


def tokens(text,*,include_stops=False):
    """Latin unigrams/bigrams; continuous Chinese character and 2/3-character grams."""
    lex=PARTS.findall(norm(text)); out=[]
    last=None
    for part in lex:
        if re.match(HAN,part):
            for w in range(1,4):
                out.extend(f"c{w}:{part[i:i+w]}" for i in range(max(0,len(part)-w+1)))
            last=None
        else:
            if include_stops or part not in STOP:
                out.append("w:"+part)
            if last is not None and (include_stops or part not in STOP or last not in STOP):
                out.append("p:"+last+" "+part)
            last=part
    return out


def core(text):
    found=set(tokens(text))
    return {t for t in found if not t.startswith("c1:")} or found


def code(token):
    # Opaque index token, not cryptographic access control. Cached tokens cannot yield UI snippets.
    return "t"+hashlib.blake2s(token.encode("utf-8"),digest_size=9).hexdigest()


def compact(text,*,maximum=450):
    freq=Counter(tokens(text,include_stops=True))
    selected=sorted(freq,key=lambda t:(t.startswith("c1:"),t))[:maximum]
    return " ".join(code(t) for t in selected for _ in range(min(freq[t],2)))


def line_feature(text,start,end,cue):
    lo=max(0,start-70); hi=min(len(text),end+65)
    around=text[lo:hi]; left=text[lo:start]; right=text[end:hi]
    objecty=r"^\s+(?:me|him|her|them|what|why|how|that|the|it|this|us)\b"
    if cue=="habit" and re.search(r"you\s+know",text[start:end],re.I):
        if re.search(r"\b(?:do|did|does|can|could|would|will)\s*$",left,re.I):
            return "lexical_question"
        if re.match(objecty,right,re.I):return "lexical_complement"
        if re.match(r"^[ \t]*[,，…]",right) or re.search(r"[,，]\s*$",left):return "discourse_boundary"
    if cue=="repeat":
        word=(EN.findall(text[start:end]) or [text[start:end][:1]])[0].casefold()
        return "emphatic_repeat" if word in EMPHATIC or re.search(r"\b(?:important|really|indeed)\b|确实|非常",around,re.I) else "turn_repeat"
    if cue=="affirmation":
        return "quoted_form" if re.search(r'["“「]\s*$',left) else "affirmative_response"
    if cue=="filler":return "filler_boundary"
    if cue=="stutter":return "stutter_trace"
    return "other"


def objects(text,offset=0,limit=24):
    collection=[]
    for label,rx in (("habit",HABIT),("filler",FILLER),("stutter",STUTTER),("repeat",REPEAT),
                     ("repair",REPAIR),("affirmation",AFFIRM),("false_start",START)):
        for m in rx.finditer(text):
            a,b=m.span("cue") if label=="false_start" else m.span()
            literal=text[a:b]
            term=(m.groupdict().get("word") or m.groupdict().get("cjk") or
                  m.groupdict().get("lead") or m.groupdict().get("han") or literal)
            if label=="affirmation" and norm(term) in ("yeah","yes","yep"):term="yeah"
            collection.append((a,b,label,norm(term)))
            if len(collection)>=4*limit:break
    if not collection:
        if len(text)<=100 and len(EN.findall(text))<=8:
            a=len(text)-len(text.lstrip()); b=len(text.rstrip())
            if b>a:collection.append((a,b,"other",norm(text[a:b])))
        else:
            # The opening and subsequent informative fragments remain real query excerpts.
            for line in re.finditer(r"[^.!?。！？\n]{1,100}",text):
                words=[m for m in PARTS.finditer(line.group()) if core(m.group())]
                if not words:continue
                first,last=words[0],words[min(3,len(words)-1)]
                a=line.start()+first.start(); b=min(a+55,line.start()+last.end())
                collection.append((a,b,"other",norm(text[a:b])))
                if len(collection)>=min(8,limit):break
    seen=set(); hits=[]
    for a,b,cue,phrase in sorted(collection,key=lambda x:(x[0],-(x[1]-x[0]),x[2])):
        if not phrase:continue
        feature=line_feature(text,a,b,cue)
        key_=(phrase,feature)
        if key_ in seen:continue
        seen.add(key_)
        hits.append(dict(id=len(hits)+1,start=a+offset,end=b+offset,text=text[a:b],term=phrase,cue=cue,
            feature=feature,before=text[max(0,a-84):a],after=text[b:b+84],language=language(text[max(0,a-60):b+60])))
        if len(hits)>=limit:break
    return hits
