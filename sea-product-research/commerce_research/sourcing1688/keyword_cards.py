"""Accept links only from the observed keyword result-list card contract."""
import re
from urllib.parse import urlsplit


def keyword_candidates(samples):
    results={}
    for sample in samples:
        parents=sample.get('parents',[])
        classes=[str(p.get('class') or '').split() for p in parents]
        if not any(any(c.startswith('resultWrap--') for c in cs) for cs in classes):continue
        if not any(any(c.startswith('offerList--') for c in cs) for cs in classes):continue
        if not any(c.startswith('offerCard--') for c in str(sample.get('class') or '').split()):continue
        link=urlsplit(sample.get('href',''))
        if link.scheme not in ('http','https') or link.hostname!='detail.1688.com' or link.username or link.password:continue
        match=re.fullmatch(r'/offer/(\d+)\.html',link.path)
        images=[u for u in sample.get('images',[]) if isinstance(u,str)
                and (urlsplit(u).hostname or '').endswith('.alicdn.com') and '/img/ibank/' in urlsplit(u).path]
        text=sample.get('text','').strip()
        if not match or not images or len(text)<10:continue
        identity=match[1]
        results.setdefault(identity,{'offer_id':identity,'url':'https://detail.1688.com/offer/'+identity+'.html',
            'card_text':text,'card_images':images,'source_class':'rendered_keyword_result_card',
            'is_ad':None,'match_status':'not_reviewed','evidence':{'card_class':sample['class'],
                'parent_classes':[p.get('class') for p in parents]}})
    return list(results.values())
