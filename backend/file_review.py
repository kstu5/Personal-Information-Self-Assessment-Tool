"""Session-scoped queue for file inspection; clients only receive opaque ids."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import copy
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import regex

from backend.documents import DocumentError
from backend.detection_context import table_date_fields, schedule_date_field, birth_date_field, date_field_role
from backend.file_context import FileContext
from backend.model_assets import MODEL_REPO

ROOT=Path(__file__).resolve().parents[1]
MAX_UPLOAD=20*1024*1024
SUFFIXES={'.txt','.csv','.tsv','.docx','.pptx','.hwpx','.hwp','.xlsx','.pdf','.png','.jpg','.jpeg'}


def digest(path): return hashlib.sha256(Path(path).read_bytes()).hexdigest()
def utf16(value): return len(value.encode('utf-16-le'))//2
def py_offset(value, offset):
    try: return len(value.encode('utf-16-le')[:offset*2].decode('utf-16-le'))
    except UnicodeError: raise DocumentError('글자 위치가 올바르지 않습니다.')


def public_characters(part):
    """Source-derived UTF-16 positions, never browser-provided edit coordinates."""
    result=[];offset=0
    for char,box in zip(part['text'],part.get('boxes',[])):
        end=offset+utf16(char)
        if not char.isspace() and box[2]>box[0] and box[3]>box[1]:result.append([offset,end,*box])
        offset=end
    return result


def replacement(text,label,choice):
    mode=choice.get('mode','keep')
    if mode=='keep': return text
    if mode=='full' or label in {'API_KEY','PASSWORD'} and mode=='partial':
        return ''.join(unit if regex.fullmatch(r'\p{White_Space}+', unit) else '█' for unit in regex.findall(r'\X', text))
    if mode=='custom':
        value=choice.get('text')
        if not isinstance(value,str) or len(value)>2000 or any(0xd800<=ord(c)<=0xdfff or ord(c)<32 and c not in '\n\t\r' for c in value): raise DocumentError('직접 수정 내용은 2,000자 이하의 텍스트여야 합니다.')
        return value
    if mode!='partial': raise DocumentError('올바른 가림 방법을 선택해 주세요.')
    digits=[i for i,c in enumerate(text) if c.isascii() and c.isdigit()]
    start,end=0,0
    if label in {'PHONE','FAX'} and len(digits)>=8:
        start=2 if text.startswith(('+82','02')) else 3 if len(digits)>=10 else 0;end=4
    elif label in {'RRN','FRN'} and len(digits)==13:start=6
    elif label in {'CARD','ACCOUNT'} and len(digits)>4:end=4
    elif label in {'AGE','HEIGHT','WEIGHT','DT_BIRTH','POSTAL_CODE'} and digits: pass
    elif label=='EMAIL' and '@' in text:
        at=text.rfind('@');return (text[0]+'*'*(at-1) if at>1 else '*')+text[at:]
    else:return text[:1]+'*'*(len(text)-1) if len(text)>1 else '*'
    hidden=set(digits[start:len(digits)-end if end else None])
    return ''.join('*' if i in hidden else c for i,c in enumerate(text))


def image_mask_boxes(candidate,mode,asset,*,pdf_text=False):
    """The preview and exporter share these exact source-pixel rectangles."""
    masked=replacement(candidate['text'],candidate['label'],{'mode':mode})
    groups=[];current=[]
    for i,box in enumerate(candidate['boxes']):
        hide=mode=='full' or mode=='partial' and candidate['label'] in {'API_KEY','PASSWORD'} or i<len(masked) and masked[i]!=candidate['text'][i]
        if hide:
            if box[2]>box[0] and box[3]>box[1]:current.append(box)
        elif current:groups.append(current);current=[]
    if current:groups.append(current)
    result=[]
    for group in groups:
        if pdf_text:
            # MuPDF removes native glyphs on any positive overlap. Keep the
            # original glyph edges and subpixel precision, without OCR padding.
            result.append([min(b[0] for b in group),min(b[1] for b in group),
                           max(b[2] for b in group),max(b[3] for b in group)])
            continue
        margin=max(2,min(6,max(b[3]-b[1] for b in group)*.06))
        result.append([max(0,math.floor(min(b[0] for b in group)-margin)),max(0,math.floor(min(b[1] for b in group)-margin)),
                       min(asset['width'],math.ceil(max(b[2] for b in group)+margin)),min(asset['height'],math.ceil(max(b[3] for b in group)+margin))])
    return result


class FileReviewStore:
    def __init__(self,detector):
        self.detector=detector
        self.root=Path(tempfile.mkdtemp(prefix='before-post-review-'))
        self.jobs={};self.lock=threading.RLock();self.pool=ThreadPoolExecutor(max_workers=1,thread_name_prefix='document-review')
        self.closed=False

    def upload(self,name,data,original=None):
        if not isinstance(name,str) or len(name)>240 or any(c in name for c in '/\\:*?"<>|') or any(ord(c)<32 for c in name) or Path(name).suffix.lower() not in SUFFIXES:
            raise DocumentError('지원하는 문서·이미지 파일을 선택해 주세요.')
        if not data or len(data)>MAX_UPLOAD: raise DocumentError('파일당 20MB까지 검사할 수 있습니다.')
        with self.lock:
            if self.closed or len(self.jobs)>=8: raise DocumentError('한 번에 8개 파일까지 열 수 있습니다. 검토가 끝난 파일을 목록에서 제거해 주세요.')
            ident=secrets.token_urlsafe(18);work=self.root/ident;work.mkdir()
            source='source'+Path(name).suffix.lower();(work/source).write_bytes(data)
            job={'id':ident,'name':name,'state':'queued','progress':'검사 대기 중','work':work,'source':source,
                 'hash':hashlib.sha256(data).hexdigest(),'original':Path(original).resolve() if original else None,
                 'revision':secrets.token_urlsafe(12),'cancel':threading.Event(),'process':None,'manifest':None,'candidates':[],
                 'output':None,'exportResult':None,'error':None}
            job['previews']={}
            self.jobs[ident]=job
            self.pool.submit(self._inspect,job)
            return self._public(job)

    def open_paths(self,paths):
        results=[]
        for path in paths:
            p=Path(path)
            try:
                if not p.is_file() or p.stat().st_size>MAX_UPLOAD: raise DocumentError('파일당 20MB까지 검사할 수 있습니다.')
                results.append(self.upload(p.name,p.read_bytes(),p))
            except (OSError,DocumentError) as e:
                results.append({'name':p.name,'state':'rejected','error':str(e) if isinstance(e,DocumentError) else '파일을 읽지 못했습니다.'})
        return results

    def _job(self,ident):
        with self.lock:
            if ident not in self.jobs: raise DocumentError('작업이 만료되었거나 제거되었습니다.')
            return self.jobs[ident]

    def _update(self,job,**fields):
        with self.lock:job.update(fields)

    def _check_cancel(self,job):
        if self.closed or job['cancel'].is_set(): raise DocumentError('작업을 취소했습니다.','cancelled')

    def _unchanged(self,job):
        if digest(job['work']/job['source'])!=job['hash']: raise DocumentError('작업 사본이 변경되어 다시 검사가 필요합니다.')
        if job['original']:
            try: same=digest(job['original'])==job['hash']
            except OSError:same=False
            if not same:raise DocumentError('검사 후 원본이 변경되거나 이동되었습니다. 파일을 다시 열어 검사해 주세요.','file_changed')

    def _adapter(self,job,action,**fields):
        self._check_cancel(job)
        response=f'{action}-result.json';spec={'action':action,'source':job['source'],'response':response,**fields}
        request=job['work']/f'{action}-request.json';request.write_text(json.dumps(spec,ensure_ascii=False),encoding='utf-8')
        cwd=ROOT/'.runtime'/'file-tools'
        if not cwd.exists():cwd.mkdir(parents=True)
        process=subprocess.Popen([sys.executable,str(ROOT/'backend'/'file_worker.py'),str(request)],cwd=cwd,
            stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        self._update(job,process=process);deadline=time.monotonic()+180
        try:
            while process.poll() is None:
                self._check_cancel(job)
                if time.monotonic()>deadline:raise DocumentError('문서 처리 시간이 3분을 넘었습니다. 문서를 나누어 검사해 주세요.','timeout')
                job['cancel'].wait(.2)
            result=job['work']/response
            if process.returncode or not result.exists():raise DocumentError('문서 읽기 도구를 실행하지 못했습니다. 설치 상태를 확인해 주세요.')
            content=json.loads(result.read_text(encoding='utf-8'))
            if not content.get('ok'):raise DocumentError(content['message'])
            return content['manifest']
        finally:
            if process.poll() is None:
                if os.name=='nt':
                    subprocess.run(['taskkill','/PID',str(process.pid),'/T','/F'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,creationflags=subprocess.CREATE_NO_WINDOW,timeout=10)
                else:process.kill()
                process.wait(timeout=10)
            self._update(job,process=None)

    def _scan(self,job,manifest,phase):
        found=[];parts=manifest['parts']; batches=[];current=[];count=0
        date_fields=table_date_fields(parts)
        # Kept only in this call. Reinspection derives fresh hints from the
        # edited copy, and no other file/job/model receives the vocabulary.
        context=FileContext(parts)
        for part_id,label in context.pdf_labels.items():
            if date_field_role(label):date_fields[part_id]=label
        from backend.secondary_review import FileReviewContexts
        review_contexts=FileReviewContexts(parts,context,date_fields)
        initial_check=getattr(self.detector,'check_initial',self.detector.check)
        # Batch short cells/paragraphs to avoid one model call per cell. Offsets are mapped back exactly.
        for p in parts:
            if current and count+len(p['text'])+2>6000:batches.append(current);current=[];count=0
            if len(p['text'])>12000:
                raise DocumentError('한 문단이 너무 깁니다. 12,000자 이하로 문단을 나누어 주세요.')
            current.append(p);count+=len(p['text'])+2
        if current:batches.append(current)
        for index,batch in enumerate(batches):
            self._check_cancel(job)
            self._update(job,progress=f'{phase} · {index+1}/{len(batches)} 구간 ({MODEL_REPO})')
            text='\n\n'.join(p['text'] for p in batch)
            # A post inspection may already own the shared model. Wait without switching detectors.
            deadline=time.monotonic()+90
            while True:
                self._check_cancel(job)
                try:result=initial_check('',text);break
                except DocumentError as e:
                    if e.code!='busy' or time.monotonic()>deadline:raise
                    job['cancel'].wait(.25)
            offsets=[];pos=0
            for p in batch:offsets.append((pos,pos+utf16(p['text']),p));pos+=utf16(p['text'])+2
            bridges=[c for c in result['candidates'] if not any(a<=c['start']<c['end']<=b for a,b,p in offsets)]
            if bridges:
                # Context across independent cells/metadata can produce a single span. Reinspect each
                # original target, rather than drop/clip the span or apply it across unrelated nodes.
                if any(not 0<=c['start']<c['end']<=utf16(text) for c in bridges):
                    raise DocumentError('검출 위치가 원문과 일치하지 않습니다.')
                affected={p['id'] for a,b,p in offsets if any(a<c['end'] and c['start']<b for c in bridges)}
                if not affected:raise DocumentError('독립된 문서 영역 사이에 걸친 검출이 있어 위치를 지정하지 못했습니다.')
                # Keep valid results from other targets: rerunning every cell
                # would remove the context of unrelated anchored identifiers.
                safe=[c for c in result['candidates'] if any(p['id'] not in affected and a<=c['start']<c['end']<=b for a,b,p in offsets)]
                for offset,_,part in offsets:
                    if part['id'] not in affected:continue
                    self._check_cancel(job)
                    deadline=time.monotonic()+90
                    while True:
                        try:single=initial_check('',part['text']);break
                        except DocumentError as e:
                            if e.code!='busy' or time.monotonic()>deadline:raise
                            self._check_cancel(job);job['cancel'].wait(.25)
                    safe.extend({**c,'start':offset+c['start'],'end':offset+c['end']} for c in single['candidates'])
                result={'candidates':safe}
            grouped={p['id']:[] for _,_,p in offsets};unmapped=[]
            for candidate in result['candidates']:
                for a,b,part in offsets:
                    if a<=candidate['start']<candidate['end']<=b:
                        grouped[part['id']].append({**candidate,'start':candidate['start']-a,'end':candidate['end']-a})
                        break
                else:unmapped.append(candidate)
            refined=list(unmapped)
            for offset,_,part in offsets:
                refined.extend({**c,'start':offset+c['start'],'end':offset+c['end']}
                               for c in context.refine(part,grouped[part['id']]))
            result={'candidates':refined}
            # Stage 2: scan every original part, including cells whose credential
            # label is in a different row/column. Never join independent values.
            from backend.credentials import merge_credentials, LABEL_NAMES, CREDENTIAL_LABELS
            from ko_pii.core.types import DetectionResult, RiskLevel
            self._update(job,progress=f'{phase} · {index+1}/{len(batches)} 구간 · API 키·인증 토큰·비밀번호 검사 중')
            if any(not any(a<=c['start']<c['end']<=b for a,b,_ in offsets) for c in result['candidates']):
                raise DocumentError('검출 위치를 원본 문서 영역과 연결하지 못했습니다.')
            keyed=[]
            for offset,_,part in offsets:
                self._check_cancel(job)
                originals={};ds=[]
                for c in result['candidates']:
                    if not offset<=c['start']<c['end']<=offset+utf16(part['text']):continue
                    a,b=py_offset(part['text'],c['start']-offset),py_offset(part['text'],c['end']-offset)
                    originals[(a,b,c['label'])]=c
                    ds.append(DetectionResult(c['label'],c['text'],a,b,RiskLevel[c['risk']],.9,
                              extra={k:c[k] for k in ('credential','contextReview') if c.get(k)}))
                fields=[(f.start,f.end,f.role) for f in context.fields[part['id']] if f.role.startswith('credential')]
                for d in merge_credentials(part['text'],ds,fields):
                    original=originals.get((d.start,d.end,d.label))
                    if d.label not in CREDENTIAL_LABELS:
                        keyed.append(original);continue
                    start=offset+utf16(part['text'][:d.start]);end=offset+utf16(part['text'][:d.end])
                    keyed.append({**(original or {}),'id':f'credential-{start}-{end}','source':'body',
                        'start':start,'end':end,'text':d.text,'label':d.label,'labelName':LABEL_NAMES[d.label],
                        'risk':d.risk_level.name,'credential':d.extra['credential']})
            result={'candidates':keyed}
            # Per-part retries can lose a DOB label stored in a different cell.
            # Recover only valid dates with explicit structural field evidence,
            # using original offsets and without overriding another type.
            for offset,_,part in offsets:
                span=birth_date_field(part['text'],date_fields.get(part['id']))
                if span is None:continue
                lo,hi=span;start=offset+utf16(part['text'][:lo]);end=offset+utf16(part['text'][:hi])
                overlaps=[c for c in result['candidates'] if start<c['end'] and c['start']<end]
                if any(c['label']!='DT_BIRTH' for c in overlaps):continue
                if len(overlaps)==1 and overlaps[0]['start']==start and overlaps[0]['end']==end:continue
                result['candidates']=[c for c in result['candidates'] if c not in overlaps]
                result['candidates'].append({'id':f'field-birth-{start}-{end}','source':'body','start':start,'end':end,
                    'text':part['text'][lo:hi],'label':'DT_BIRTH','labelName':'생년월일','risk':'HIGH'})
            result['candidates'].sort(key=lambda c:(c['start'],c['end']))
            # Run a separate candidate-centred model pass after original field
            # and table boundaries have been restored. Do not ask the user to
            # supply the context that the file already contains.
            if hasattr(self.detector,'review') and result['candidates']:
                self._update(job,progress=f'{phase} · {index+1}/{len(batches)} 구간 · 유형별 주변 문맥 검토 중')
                deadline=time.monotonic()+90
                while True:
                    self._check_cancel(job)
                    try:
                        scopes=review_contexts.scopes(offsets)
                        cancellable=getattr(self.detector,'review_cancellable',None)
                        result=cancellable(text,result['candidates'],scopes,job['cancel']) if cancellable else self.detector.review(text,result['candidates'],scopes)
                        break
                    except DocumentError as e:
                        if e.code!='busy' or time.monotonic()>deadline:raise
                        job['cancel'].wait(.25)
            for c in result['candidates']:
                for a,b,p in offsets:
                    if a<=c['start']<c['end']<=b:
                        start,end=c['start']-a,c['end']-a
                        lo,hi=py_offset(p['text'],start),py_offset(p['text'],end)
                        if p['text'][lo:hi]!=c['text']:raise DocumentError('검출 위치가 원문과 일치하지 않습니다.')
                        if c['label']=='DT_BIRTH' and schedule_date_field(p['text'],date_fields.get(p['id'])):
                            break
                        item={**c,'id':f"{p['id']}:{start}:{end}:{c['label']}",'part':p['id'],'start':start,'end':end,'location':p['location'],
                              'readingMethod':p.get('readingMethod','ocr' if p.get('asset') and p.get('target',{}).get('kind')=='raster' else 'native')}
                        if p.get('editable') is False:item.update(editable=False,readOnlyReason=p.get('readOnlyReason','이 글자 구간은 수정할 수 없습니다.'))
                        if c['label']=='DT_BIRTH' and birth_date_field(p['text'],date_fields.get(p['id'])):
                            item['contextReview']={**c.get('contextReview',{}),'state':'supported','reason':'표의 생년월일 항목과 연결된 날짜입니다.'}
                        if c['label']=='PERSON' and c.get('contextReview',{}).get('state')=='uncertain':
                            if any(f.role=='person' and utf16(p['text'][:f.start])<=start<end<=utf16(p['text'][:f.end]) for f in context.fields[p['id']]):
                                # An organization/model conflict remains ambiguous; a short
                                # name in a structurally explicit person cell is supported.
                                if c['contextReview'].get('basis')=='short_name':
                                    item['contextReview']={**c.get('contextReview',{}),'state':'supported','reason':'표의 성명 항목과 연결된 이름입니다.'}
                        item['partialText']=replacement(c['text'],c['label'],{'mode':'partial'})
                        item['imageTextEditable']=manifest['kind'] in {'.png','.jpg','.jpeg'} and bool(p.get('asset'))
                        if p.get('asset'):
                            item['asset']=p['asset'];item['boxes']=p['boxes'][lo:hi]
                            asset=next(v for v in manifest['assets'] if v['id']==p['asset'])
                            item['maskBoxes']={mode:image_mask_boxes(item,mode,asset,pdf_text=p['target']['kind']=='pdftext') for mode in ('full','partial')}
                            if 'ocrConfidences' in p:
                                values=[v for v in p['ocrConfidences'][lo:hi] if v is not None]
                                item['ocrConfidence']=round(min(values),1) if values else 0
                        found.append(item);break
                else:
                    # A model span may not be allowed to bridge independent document targets.
                    raise DocumentError('독립된 문서 영역 사이에 걸친 검출이 있어 안전하게 위치를 지정하지 못했습니다. 문서를 나누어 검사해 주세요.')
            if len(found)>6000:raise DocumentError('검출 후보가 6천 개를 넘었습니다. 문서를 나누어 검사해 주세요.')
        return found

    def _inspect(self,job):
        try:
            self._update(job,state='reading',progress='작업 사본에서 문서·기록·이미지 읽는 중')
            manifest=self._adapter(job,'read')
            self._update(job,state='checking',manifest=manifest)
            candidates=self._scan(job,manifest,'개인정보 검사')
            self._check_cancel(job)
            self._update(job,state='ready',candidates=candidates,progress='검토할 준비가 되었어요.')
        except Exception as e:self._failed(job,e)

    def _failed(self,job,e):
        self._update(job,state='cancelled' if job['cancel'].is_set() else 'error',error=str(e) if isinstance(e,DocumentError) else '파일 작업을 완료하지 못했습니다. 원본은 변경되지 않았습니다.',progress='')
        if job['cancel'].is_set():self._cleanup(job)

    def status(self,ident):
        with self.lock:return self._public(self._job(ident))

    def list_jobs(self):
        with self.lock:return [self._public(job) for job in self.jobs.values()]

    def _keyword_job(self, ident, revision):
        job = self._job(ident)
        if job['state'] != 'ready' or job['revision'] != revision:
            raise DocumentError('검사 결과가 바뀌었습니다. 원문을 다시 검색해 주세요.')
        self._check_cancel(job)
        self._unchanged(job)
        if not job['manifest'] or job['manifest']['blockers'] and job['manifest']['kind']!='.hwp':
            raise DocumentError('이 파일은 지원 범위를 확인한 뒤 다시 열어 주세요.')
        return job

    def search_keywords(self, ident, revision, query):
        from backend.file_keywords import keyword_matches
        with self.lock:
            job = self._keyword_job(ident, revision)
            return {'matches': keyword_matches(job['manifest']['parts'], job['candidates'], query)}

    def _manual_candidate(self, job, part, start, end, label='USER_DEFINED',identifier=None):
        # The client supplies only source positions. Text and image coordinates
        # always come from the inspected, unchanged source on the server.
        if type(start) is not int or type(end) is not int or not 0 <= start < end <= utf16(part['text']):
            raise DocumentError('원문 안의 글자 범위를 선택해 주세요.')
        lo, hi = py_offset(part['text'], start), py_offset(part['text'], end)
        text = part['text'][lo:hi]
        if not text.strip() or len(text) > 12000:
            raise DocumentError('한 문단·셀 안에서 12,000자 이하의 내용을 선택해 주세요.')
        from backend.manual_types import manual_type
        metadata=manual_type(label)
        item = dict(id=identifier or f"{part['id']}:{start}:{end}:{label}:{secrets.token_urlsafe(6)}",
                    part=part['id'], start=start, end=end, text=text, location=part['location'],
                    readingMethod=part.get('readingMethod', 'ocr' if part.get('asset') else 'native'),
                    source='body', **metadata, addedByUser=True,
                    partialText=replacement(text, label, {'mode': 'partial'}),
                    imageTextEditable=job['manifest']['kind'] in {'.png', '.jpg', '.jpeg'} and bool(part.get('asset')))
        if part.get('editable') is False:item.update(editable=False,readOnlyReason=part.get('readOnlyReason','이 글자 구간은 수정할 수 없습니다.'))
        if part.get('asset'):
            boxes = part.get('boxes', [])[lo:hi]
            if not any(b[2] > b[0] and b[3] > b[1] for b in boxes):
                raise DocumentError('이미지 글자 위치가 없습니다. 이미지에서 영역을 직접 지정해 주세요.')
            item.update(asset=part['asset'], boxes=boxes)
            asset = next(a for a in job['manifest']['assets'] if a['id'] == part['asset'])
            item['maskBoxes'] = {mode: image_mask_boxes(item, mode, asset, pdf_text=part['target']['kind']=='pdftext')
                                 for mode in ('full', 'partial')}
        return item

    def _set_candidates(self, job, candidates):
        source_preview=job['previews'].get('source')
        reusable=source_preview and source_preview['state']=='ready' and source_preview['version']==job['revision'] and 'textRanges' in source_preview
        order = {p['id']: i for i, p in enumerate(job['manifest']['parts'])}
        job['candidates'] = sorted(candidates, key=lambda c: (order[c['part']], c['start'], c['end']))
        job['revision'] = secrets.token_urlsafe(12)
        job['exportResult'] = None
        job['outputManifest'] = None
        job['output'] = None
        if reusable:
            from backend.document_preview import links_from_ranges
            job['previews']['source']={**source_preview,'version':job['revision'],
                'links':links_from_ranges(job['candidates'],source_preview['textRanges'],source_preview['pages'],source_preview['links'])}
        return self._public(job)

    def add_range(self, ident, revision, part_id, start, end, replace_id=None,label='USER_DEFINED'):
        with self.lock:
            job = self._keyword_job(ident, revision)
            part = next((p for p in job['manifest']['parts'] if p['id'] == part_id), None)
            previous = next((c for c in job['candidates'] if c['id'] == replace_id), None) if replace_id else None
            if not part or replace_id is not None and (not previous or previous['part'] != part_id):
                raise DocumentError('현재 원문과 같은 위치의 후보를 선택해 주세요.')
            item = self._manual_candidate(job, part, start, end,label)
            remaining = [c for c in job['candidates'] if c['id'] != replace_id]
            if any(c['part'] == part_id and start < c['end'] and c['start'] < end for c in remaining):
                raise DocumentError('다른 검토 후보와 범위가 겹칩니다. 범위를 줄이거나 해당 후보를 먼저 제외하세요.')
            if len(remaining) >= 6000:
                raise DocumentError('후보는 6천 개까지 추가할 수 있습니다.')
            return self._set_candidates(job, remaining + [item])

    def set_manual_type(self,ident,revision,ids,label):
        with self.lock:
            job=self._keyword_job(ident,revision)
            from backend.manual_types import manual_type
            manual_type(label)
            targets=set(ids)
            chosen=[c for c in job['candidates'] if c['id'] in targets]
            if not ids or len(ids)>6000 or len(targets)!=len(ids) or len(chosen)!=len(ids) or any(not c.get('addedByUser') for c in chosen):
                raise DocumentError('유형을 지정할 현재 사용자 추가 항목을 선택해 주세요.')
            parts={p['id']:p for p in job['manifest']['parts']}
            replacements={c['id']:self._manual_candidate(job,parts[c['part']],c['start'],c['end'],label,c['id']) for c in chosen}
            return self._set_candidates(job,[replacements.get(c['id'],c) for c in job['candidates']])

    def exclude_candidates(self, ident, revision, ids):
        with self.lock:
            job = self._keyword_job(ident, revision)
            known = {c['id'] for c in job['candidates']}
            if not isinstance(ids, list) or not ids or len(ids) > 6000 or any(not isinstance(key, str) for key in ids) or len(set(ids)) != len(ids) or any(key not in known for key in ids):
                raise DocumentError('제외할 현재 후보를 선택해 주세요.')
            # No restoration history: reselecting the source creates a new,
            # unassigned manual candidate instead of recovering old choices.
            targets = set(ids)
            return self._set_candidates(job, [c for c in job['candidates'] if c['id'] not in targets])

    def add_keywords(self, ident, revision, query, matches,label='USER_DEFINED'):
        from backend.file_keywords import keyword_matches
        with self.lock:
            job = self._keyword_job(ident, revision)
            if not isinstance(matches, list) or not matches or len(matches) > 6000 or any(not isinstance(m, str) for m in matches) or len(set(matches)) != len(matches):
                raise DocumentError('추가할 검색 결과를 선택해 주세요.')
            available = {m['id']: m for m in keyword_matches(job['manifest']['parts'], job['candidates'], query)}
            if any(m not in available or available[m]['reason'] for m in matches):
                raise DocumentError('이미 후보가 있거나 원문과 일치하지 않는 위치입니다. 다시 검색해 주세요.')
            if len(job['candidates']) + len(matches) > 6000:
                raise DocumentError('후보는 6천 개까지 추가할 수 있습니다. 파일을 나누어 검사해 주세요.')
            parts = {p['id']: p for p in job['manifest']['parts']}
            added = []
            for key in matches:
                match = available[key]
                part = parts[match['part']]
                added.append(self._manual_candidate(job, part, match['start'], match['end'],label))
            # Validate everything before changing the session; never modify source bytes.
            return self._set_candidates(job, job['candidates'] + added)

    def _public(self,job):
        m=job['manifest']
        from backend.auto_mask import proposals
        automatic = proposals(job['candidates'], job.setdefault('autoAliases', {}))
        return {'id':job['id'],'name':job['name'],'state':job['state'],'progress':job['progress'],'revision':job['revision'],
            'error':job['error'],'candidates':[{**copy.deepcopy(c),'autoMask':automatic[c['id']]} for c in job['candidates']],
            'manifest':None if m is None else {**{k:copy.deepcopy(v) for k,v in m.items() if k not in {'parts','assets'}},
                'parts':[{**{k:v for k,v in p.items() if k not in {'target','boxes','ocrConfidences'}},**({'characters':public_characters(p)} if p.get('asset') else {})} for p in m['parts']],
                'assets':[{k:v for k,v in a.items() if k not in {'target','file'}} for a in m['assets']]},
            'exportResult':copy.deepcopy(job['exportResult'])}

    def asset(self,ident,asset_id,output=False):
        job=self._job(ident);manifest=job.get('outputManifest') if output else job['manifest']
        if not manifest:raise DocumentError('미리보기가 아직 준비되지 않았습니다.')
        a=next((a for a in manifest['assets'] if a['id']==asset_id),None)
        if not a:raise DocumentError('미리보기 위치를 찾을 수 없습니다.')
        return job['work']/('verification' if output else '')/a['file']

    def preview(self,ident,output=False,retry=False):
        job=self._job(ident);key='output' if output else 'source'
        self._check_cancel(job)
        self._unchanged(job)
        if output and job.get('exportResult'):self.output(ident)
        with self.lock:
            version=(job.get('exportResult') or {}).get('sha256') if output else job['revision']
            cached=job['previews'].get(key)
            if cached and cached['version']==version and not (retry and cached['state']=='error'):
                return self._public_preview(cached)
            if not version or job['state']!='ready':raise DocumentError('검사와 사본 생성이 끝난 뒤 문서 화면을 열어 주세요.')
            if not job['manifest'] or job['manifest']['kind'] not in {'.docx','.pptx'}:
                raise DocumentError('이 형식은 텍스트·셀 또는 이미지 화면에서 확인해 주세요.')
            self._unchanged(job)
            if cached and cached['state'] in {'ready','error'}:
                previous=(job['work']/cached['directory']).resolve()
                if previous.is_relative_to(job['work'].resolve()) and previous.name.startswith('preview-'):
                    shutil.rmtree(previous,ignore_errors=True)
            directory='preview-'+key+'-'+secrets.token_hex(6)
            cached={'state':'queued','version':version,'directory':directory,'pages':[],'links':{},'warnings':[]}
            job['previews'][key]=cached
            self.pool.submit(self._preview,job,key,cached)
            return self._public_preview(cached)

    @staticmethod
    def _public_preview(value):
        return {k:copy.deepcopy(v) for k,v in value.items() if k not in {'directory'}} | {
            'pages':[{k:v for k,v in p.items() if k!='file'} for p in value['pages']]}

    def _preview(self,job,key,cached):
        try:
            self._check_cancel(job);self._unchanged(job)
            output=key=='output'
            if output and (job.get('exportResult') or {}).get('sha256')!=cached['version']:return
            if output:self.output(job['id'])
            manifest=job.get('outputManifest') if output else job['manifest']
            candidates=job['exportResult']['candidates'] if output else job['candidates']
            with self.lock:cached['state']='rendering'
            value=self._adapter(job,'preview',source=job['output'] if output else job['source'],
                previewDirectory=cached['directory'],parts=manifest['parts'],candidates=candidates,
                assets=manifest['assets'],assetDirectory='verification' if output else '')
            self._check_cancel(job);self._unchanged(job)
            if output:self.output(job['id'])
            with self.lock:
                if job['previews'].get(key) is cached:cached.update(value)
        except Exception as e:
            with self.lock:
                cached.update(state='error',message=str(e) if isinstance(e,DocumentError) else '문서 화면을 만들지 못했습니다. 텍스트 · 위치에서 계속 검토해 주세요.')
            if job['cancel'].is_set():self._cleanup(job)

    def preview_asset(self,ident,page,output=False):
        job=self._job(ident);self._check_cancel(job);self._unchanged(job)
        if output:self.output(ident)
        value=job['previews'].get('output' if output else 'source')
        version=(job.get('exportResult') or {}).get('sha256') if output else job['revision']
        if not value or value['state']!='ready' or value['version']!=version or type(page) is not int or not 0<=page<len(value['pages']):
            raise DocumentError('문서 화면이 아직 준비되지 않았거나 바뀌었습니다. 다시 열어 주세요.')
        return job['work']/value['directory']/value['pages'][page]['file']

    def _selection(self,job,revision,choices,manual,text_edits=None):
        with self.lock:
            if job['state']!='ready' or revision!=job['revision']:raise DocumentError('현재 검사 결과와 일치하지 않습니다. 준비가 끝난 뒤 다시 시도해 주세요.')
            if job['manifest']['blockers']:raise DocumentError(job['manifest']['blockers'][0])
            if not isinstance(choices,dict) or len(choices)>6000 or not isinstance(manual,list) or len(manual)>1000:raise DocumentError('선택한 항목 수가 올바르지 않습니다.')
            known={c['id']:c for c in job['candidates']}
            if any(k not in known for k in choices):raise DocumentError('검사 결과에 없는 항목입니다.')
            if any(not isinstance(v,dict) or v.get('mode') not in {'keep','partial','full','custom'} for v in choices.values()):raise DocumentError('가림 선택이 올바르지 않습니다.')
            edits={};regions=[];image_edits=[]; parts={p['id']:p for p in job['manifest']['parts']}
            for p in parts.values():
                selected=[c for c in job['candidates'] if c['part']==p['id'] and choices.get(c['id'],{}).get('mode','keep')!='keep']
                if not selected:continue
                if p.get('editable') is False:raise DocumentError(p.get('readOnlyReason','이 글자 구간은 수정할 수 없습니다.'))
                value=p['text'];is_image=bool(p.get('asset'))
                for c in sorted(selected,key=lambda c:c['start'],reverse=True):
                    choice=choices[c['id']]
                    if not isinstance(choice,dict):raise DocumentError('가림 선택이 올바르지 않습니다.')
                    new=replacement(c['text'],c['label'],choice)
                    if is_image:
                        if c.get('imageTextEditable'):
                            from backend.image_edit import validate_text,ImageEditError
                            new='비공개' if choice['mode']=='full' or c['label'] in {'API_KEY','PASSWORD'} and choice['mode']=='partial' else new
                            try:validate_text(new)
                            except ImageEditError as e:raise DocumentError(str(e))
                            image_edits.append({'asset':p['asset'],'box':c['maskBoxes']['full'][0],'text':new,'originalText':c['text']})
                        else:
                            if choice.get('mode')=='custom':raise DocumentError('PDF·내장 이미지는 영역 가림을 이용해 주세요. 문구 교체는 PNG·JPG·JPEG 파일에서 지원합니다.')
                            regions.extend({'asset':p['asset'],'box':b} for b in c['maskBoxes'][choice['mode']])
                    else:
                        lo,hi=py_offset(value,c['start']),py_offset(value,c['end'])
                        if value[lo:hi]!=c['text']:raise DocumentError('수정할 위치가 원문과 일치하지 않습니다.')
                        value=value[:lo]+new+value[hi:]
                if not is_image:edits[p['id']]=value
            for pid,value in (text_edits or {}).items():
                part=parts.get(pid)
                if not part or part.get('asset') or part.get('editable') is False or part['target']['kind']=='readonly':raise DocumentError('직접 수정할 수 없는 영역입니다.')
                if not isinstance(value,str) or len(value)>12000 or any(0xd800<=ord(c)<=0xdfff or ord(c)<32 and c not in '\n\t\r' for c in value):raise DocumentError('직접 수정은 영역당 12,000자 이하로 입력해 주세요.')
                edits[pid]=value
            assets={a['id']:a for a in job['manifest']['assets']}
            for r in manual:
                if not isinstance(r,dict) or r.get('asset') not in assets or not isinstance(r.get('box'),list):raise DocumentError('직접 지정한 영역이 올바르지 않습니다.')
                b=r['box'];a=assets[r['asset']]
                if len(b)!=4 or any(type(x) not in (int,float) or not math.isfinite(x) for x in b) or not(0<=b[0]<b[2]<=a['width'] and 0<=b[1]<b[3]<=a['height']):raise DocumentError('직접 지정한 영역이 이미지 밖에 있습니다.')
                regions.append({'asset':r['asset'],'box':b})
            if len(regions)>20000:raise DocumentError('가림 영역이 너무 많습니다. 문서를 나누어 처리해 주세요.')
            return edits,regions,image_edits

    def export(self,ident,revision,choices,manual,text_edits=None):
        job=self._job(ident)
        with self.lock:
            edits,regions,image_edits=self._selection(job,revision,choices,manual,text_edits)
            job.update(state='exporting',progress='선택한 내용을 새 사본에 적용하는 중',exportResult=None,output=None,error=None)
            self.pool.submit(self._export,job,edits,regions,image_edits)
            return self._public(job)

    def _export(self,job,edits,regions,image_edits=None):
        try:
            self._unchanged(job)
            output='reviewed'+job['manifest']['outputSuffix']
            manifest=self._adapter(job,'export',output=output,edits=edits,regions=regions,imageEdits=image_edits or [])
            candidates=self._scan(job,manifest,'수정 사본 재검사')
            self._check_cancel(job);self._unchanged(job)
            filename=Path(job['name']).stem[:80]+'_개인정보처리본_'+time.strftime('%Y%m%d_%H%M%S')+job['manifest']['outputSuffix']
            self._update(job,state='ready',progress='수정 사본을 다시 열어 검사했습니다. 결과를 확인한 뒤 저장해 주세요.',output=output,outputManifest=manifest,
                exportResult={'filename':filename,'candidates':candidates,'parts':[{k:v for k,v in p.items() if k not in {'target','boxes','ocrConfidences'}} for p in manifest['parts']],
                              'assets':[{k:v for k,v in a.items() if k not in {'target','file'}} for a in manifest['assets']],
                              'warnings':manifest['warnings'],'tableSize':manifest.get('tableSize'),'sha256':digest(job['work']/output)})
        except Exception as e:
            self._failed(job,e)
            if not job['cancel'].is_set():self._update(job,state='ready',output=None)

    def image_draft(self,ident,revision,choices,manual):
        job=self._job(ident)
        self._unchanged(job)
        with self.lock:
            if job['manifest'] is None or job['manifest']['kind'] not in {'.png','.jpg','.jpeg'}:
                raise DocumentError('이미지 문구 미리보기는 PNG·JPG·JPEG 파일에서 지원합니다.')
            _,regions,image_edits=self._selection(job,revision,choices,manual)
            version=hashlib.sha256(json.dumps(['image-text-v2',revision,choices,manual],sort_keys=True,ensure_ascii=False).encode()).hexdigest()
            cached=job.get('imageDraft')
            if cached and cached['version']==version:
                return {k:v for k,v in cached.items() if k not in {'directory'}}
            cached={'state':'queued','version':version,'directory':'image-draft-'+secrets.token_hex(8)}
            job['imageDraft']=cached
            self.pool.submit(self._image_draft,job,cached,image_edits,regions)
            return {k:v for k,v in cached.items() if k!='directory'}

    def _image_draft(self,job,cached,image_edits,regions):
        directory=job['work']/cached['directory']
        try:
            if job.get('imageDraft') is not cached:return
            self._check_cancel(job);self._unchanged(job)
            directory.mkdir()
            asset=job['manifest']['assets'][0]
            with self.lock:cached['state']='rendering'
            value=self._adapter(job,'image-draft',image=asset['file'],output=cached['directory']+'/image.png',imageEdits=image_edits,regions=regions)
            self._check_cancel(job);self._unchanged(job)
            with self.lock:
                if job.get('imageDraft') is cached:cached.update(state='ready',warnings=value.get('warnings',[]))
        except Exception as e:
            with self.lock:cached.update(state='error',message=str(e) if isinstance(e,DocumentError) else '이미지 미리보기를 만들지 못했습니다.')
        finally:
            # Retain only the latest private preview, including rapid typing/cancel.
            for old in job['work'].glob('image-draft-*'):
                if old.is_dir() and old.name!=(job.get('imageDraft') or {}).get('directory'):shutil.rmtree(old,ignore_errors=True)

    def image_draft_asset(self,ident,version):
        job=self._job(ident);self._unchanged(job)
        cached=job.get('imageDraft')
        if not cached or cached['state']!='ready' or cached['version']!=version:
            raise DocumentError('현재 선택과 일치하는 이미지 미리보기가 없습니다. 다시 확인해 주세요.')
        return job['work']/cached['directory']/'image.png'

    def output(self,ident):
        job=self._job(ident)
        if job['state']!='ready' or not job['output'] or not job['exportResult']:raise DocumentError('검증된 수정 사본이 없습니다.')
        self._unchanged(job)
        path=job['work']/job['output']
        if digest(path)!=job['exportResult']['sha256']:raise DocumentError('수정 사본이 변경되었습니다. 다시 생성해 주세요.')
        return path,job['exportResult']['filename']

    def save_new(self,ident,destination):
        source,name=self.output(ident);dest=Path(destination).resolve()
        if dest.suffix.lower()!=source.suffix.lower():raise DocumentError('파일 확장자를 바꾸지 말고 저장해 주세요.')
        temp=None
        # Stage a complete file beside the destination. Publish without replacing any existing path.
        try:
            if dest.exists():raise FileExistsError()
            with tempfile.NamedTemporaryFile(dir=dest.parent,prefix='.before-post-copy-',suffix='.tmp',delete=False) as f:
                temp=Path(f.name);f.write(source.read_bytes());f.flush();os.fsync(f.fileno())
            if os.name=='nt':os.rename(temp,dest)  # Windows rename fails when the destination exists.
            else:os.link(temp,dest)
        except FileExistsError:raise DocumentError('기존 파일에는 덮어쓰지 않습니다. 새 파일 이름을 선택해 주세요.')
        except OSError:raise DocumentError('선택한 위치에 사본을 저장하지 못했습니다.')
        finally:
            if temp is not None:temp.unlink(missing_ok=True)
        return {'saved':True,'name':dest.name}

    def cancel(self,ident):
        job=self._job(ident);job['cancel'].set()
        if job['state'] in {'ready','error','cancelled','queued'}:
            self._update(job,state='cancelled');self._cleanup(job)
        return {'cancelled':True}

    def remove(self,ident):
        self.cancel(ident)
        with self.lock:self.jobs.pop(ident,None)
        return {'removed':True}

    def _cleanup(self,job):
        if not job.get('process'):shutil.rmtree(job['work'],ignore_errors=True)

    def close(self):
        self.closed=True
        with self.lock:
            for job in self.jobs.values():job['cancel'].set()
        self.pool.shutdown(wait=True,cancel_futures=True)
        shutil.rmtree(self.root,ignore_errors=True)
