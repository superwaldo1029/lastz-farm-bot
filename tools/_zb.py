import gamecap, struct, sys
def bodies(path, port=8497):
    d=gamecap._Decoder(port); streams={}
    with open(path,'rb') as f:
        for ts,buf,lt in gamecap._reader(f):
            try: ip=gamecap._ip(buf,lt)
            except Exception: continue
            t=getattr(ip,'data',None)
            if hasattr(t,'sport') and t.data and t.sport in d.ports:
                streams.setdefault(t.dport,[]).append((t.seq,bytes(t.data)))
    out=[]
    for k,segs in streams.items():
        segs.sort(); buf=b''; seen=set()
        for s,p in segs:
            if s not in seen: seen.add(s); buf+=p
        i=buf.find(b'\x80') if buf[:1]!=b'\x80' else 0
        while 0<=i < len(buf)-5:
            fl=buf[i]
            if not fl&0x80: break
            hdr=5 if fl&0x08 else 3
            ln=struct.unpack('>I',buf[i+1:i+5])[0] if hdr==5 else struct.unpack('>H',buf[i+1:i+3])[0]
            if fl&0x20: out.append(buf[i+hdr:i+hdr+ln])
            i+=hdr+ln
    return out
