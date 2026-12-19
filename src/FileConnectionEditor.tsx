import {useEffect,useRef,useState} from 'react';
import type {DocumentJob,FileCandidate,FileSelection} from './documentTypes';
import type {MaskChoice,MaskChoices} from './masking';
import {MODE_NAMES} from './masking';
import {fileReplacement} from './documentDraft';
import {allocatePseudonyms,canPseudonymize,connectionMembers,EMPTY_CONNECTIONS,personKey,sameConnectionValues,validConnections} from './fileConnections';
import type {ConnectionState} from './fileConnections';
import './file-connections.css';

type Method='partial'|'full'|'pseudonym'|'auto';
type Plan={choices:MaskChoices;aliases:Record<string,string>;previous:MaskChoices;revision:string;relationships:string;textEdits:FileSelection['textEdits'];regions:FileSelection['regions']};
type Props={job:DocumentJob;selection:FileSelection;focus:FileCandidate|undefined;locked:boolean;
  onState:(patch:Partial<FileSelection>)=>void;onChange:(patch:Partial<FileSelection>)=>void;
  onLocate:(candidate:FileCandidate)=>void;onExclude:(ids:string[])=>void};

export function FileConnections({job,selection:s,focus,locked,onState,onChange,onLocate:moveTo,onExclude}:Props){
  const all=job.candidates,state=validConnections(s.connections||EMPTY_CONNECTIONS,all);
  const relationships=JSON.stringify([state.groups,state.people]);
  const [same,setSame]=useState(false),[scope,setScope]=useState(''),[editing,setEditing]=useState('');
  const [open,setOpen]=useState(false),[relatedType,setRelatedType]=useState(''),[query,setQuery]=useState('');
  const [draft,setDraft]=useState<string[]>([]),[picked,setPicked]=useState<string[]|null>(null);
  const [plan,setPlan]=useState<Plan|null>(null),[error,setError]=useState('');
  const navigation=useRef<string|null>(null);
  useEffect(()=>{
    if(navigation.current===focus?.id){navigation.current=null;return;}
    setSame(false);setScope('');setPicked(null);setPlan(null);setError('');
  },[job.id,focus?.id]);
  useEffect(()=>{setPlan(null);},[job.revision,s.choices,s.textEdits,s.regions,relationships]);
  const group=state.groups.find(g=>g.id===editing),primary=all.find(c=>c.id===group?.primary);
  const scoped=state.groups.find(g=>g.id===scope);
  const base=scoped?connectionMembers(scoped,all):focus?[focus]:[];
  const options=same?sameConnectionValues(base,all,state):base;
  const selected=options.filter(c=>picked===null||picked.includes(c.id));
  const review=state.groups.find(g=>g.id===state.review);
  const reviewed=review?connectionMembers(review,all):[];
  const reviewIndex=reviewed.findIndex(c=>c.id===focus?.id);
  const name=(id:string)=>{const c=all.find(c=>c.id===id);return c?c.text+' · '+c.location:'주 정보 위치를 다시 지정하세요';};
  const choiceName=(id:string)=>{const value=s.choices[id];return value?.mode==='custom'&&value.source==='pseudonym'?'가명 치환':value?MODE_NAMES[value.mode]:'미설정';};
  function onLocate(c:FileCandidate){if(c.id!==focus?.id)navigation.current=c.id;moveTo(c);}
  const save=(patch:Partial<ConnectionState>)=>onState({connections:{...state,...patch}});
  function attempt(action:()=>void){try{setError('');action();}catch(e){setError(e instanceof Error?e.message:'처리하지 못했습니다.');}}
  function makePrimary(){
    if(!focus)return;
    const existing=state.groups.find(g=>g.primary===focus.id);
    const next=existing||{id:crypto.randomUUID(),primary:focus.id,members:[focus.id]};
    if(!existing)save({groups:[...state.groups,next]});
    setEditing(next.id);setOpen(false);
  }
  function attach(c:FileCandidate){
    if(!group||!primary)throw Error('연결할 묶음과 주 정보를 먼저 선택하세요.');
    if(c.label===primary.label)throw Error('주 유형과 같은 유형은 추가하지 않습니다. 같은 값의 반복 위치는 동일값 체크를 사용하세요.');
    if(c.label==='PERSON'&&state.people[c.id]==='?')throw Error('이름의 동명이인 분류를 먼저 확인하세요.');
    checkPeople(all.filter(v=>group.members.includes(v.id)||v.id===c.id));
    save({groups:state.groups.map(g=>g.id===group.id?{...g,members:[...new Set([...g.members,c.id])]}:g)});
  }
  function openRelated(){
    if(!group||!primary)throw Error('주 정보를 먼저 지정하세요.');
    setDraft(group.members.filter(id=>id!==primary.id));setRelatedType('');setQuery('');setOpen(true);
  }
  function commitRelated(){
    if(!group||!primary)return;
    const ids=all.filter(c=>draft.includes(c.id)&&c.label!==primary.label).map(c=>c.id);
    checkPeople(all.filter(c=>[primary.id,...ids].includes(c.id)));
    save({groups:state.groups.map(g=>g.id===group.id?{...g,members:[primary.id,...ids]}:g)});setOpen(false);
  }
  function checkPeople(candidates:FileCandidate[]){
    const names=candidates.filter(c=>c.label==='PERSON');
    for(const c of names){
      if(names.some(other=>other.text===c.text&&state.people[c.id]&&state.people[other.id]&&state.people[c.id]!==state.people[other.id]))throw Error('동명이인이 서로 다른 사람으로 분류되어 있습니다. 같은 묶음에 연결할 수 없습니다.');
    }
  }
  function prepare(method:Method){
    if(!selected.length)throw Error('처리할 위치를 선택하세요.');
    if(scoped&&!all.some(c=>c.id===scoped.primary))throw Error('이 묶음의 주 정보 위치가 바뀌었습니다. 묶음을 다시 구성하세요.');
    if(selected.some(c=>c.editable===false||c.part in s.textEdits))throw Error('수정 제한 또는 영역 직접 수정 위치가 있습니다. 해당 위치를 해제하고 다시 검토하세요.');
    if(scoped&&selected.some(c=>c.label==='PERSON'&&state.people[c.id]==='?'))throw Error('묶음 이름에 미분류 동명이인이 있습니다. 먼저 분류하거나 해당 위치를 해제하세요.');
    if(scoped)checkPeople(selected);
    const values:MaskChoices={};
    let aliases=state.aliases;
    if(method==='pseudonym'){
      // Explicit same-value selection shares one allocation; unrelated individual names remain separate.
    const batchKey=scope||(same?'same:'+base[0]?.label+':'+base[0]?.text:undefined);
      const result=allocatePseudonyms(selected,all,state,batchKey,job.manifest?.parts.map(p=>p.text));aliases=result.aliases;
      for(const c of selected)values[c.id]={mode:'custom',text:result.values[c.id],source:'pseudonym'};
    }else for(const c of selected){
      const value:MaskChoice|null=method==='auto'?c.autoMask?.choice||null:{mode:method};
      if(!value)throw Error(c.labelName+'은 자동 기준이 없습니다. 처리 방법을 직접 선택하세요.');
      values[c.id]=value;
    }
    // Every path, including quick choices, refuses collisions with manual image regions.
    for(const c of selected){
      const boxes=c.maskBoxes?.full||c.boxes||[];
      if(c.asset&&s.regions.some(r=>r.asset===c.asset&&boxes.some(b=>b[0]<r.box[2]&&b[2]>r.box[0]&&b[1]<r.box[3]&&b[3]>r.box[1])))throw Error(c.location+'의 직접 가림 영역과 겹칩니다.');
    }
    const next:Plan={choices:values,aliases,previous:s.choices,revision:job.revision,relationships,textEdits:s.textEdits,regions:s.regions};
    if(selected.length===1&&!same&&!scope)commit(next);else setPlan(next);
  }
  function commit(next:Plan){
    if(next.revision!==job.revision||next.relationships!==relationships||next.previous!==s.choices||next.textEdits!==s.textEdits||next.regions!==s.regions)throw Error('검토 후 파일이나 처리 선택이 바뀌었습니다. 다시 검토하세요.');
    const before:MaskChoices={};for(const id of Object.keys(next.choices))if(s.choices[id])before[id]=s.choices[id];
    onChange({choices:{...s.choices,...next.choices},connections:{...state,aliases:next.aliases,last:{before,applied:next.choices}},draftView:'original'});
    setPlan(null);
  }
  function undo(){
    const last=state.last;if(!last)return;const choices={...s.choices};
    for(const [id,value] of Object.entries(last.applied))if(choices[id]===value){if(last.before[id])choices[id]=last.before[id];else delete choices[id];}
    onChange({choices,connections:{...state,last:undefined},draftView:'original'});
  }
  function classify(value:string,id:string){
    if(s.choices[id])throw Error('이미 처리한 이름입니다. 먼저 해당 처리 선택을 취소한 뒤 분류하세요.');
    save({people:{...state.people,[id]:value}});
  }
  function inspect(id:string){
    save({review:id});const g=state.groups.find(g=>g.id===id),c=all.find(c=>c.id===g?.primary);
    if(c)onLocate(c);
  }
  const labelNames=[...new Map(all.map(c=>[c.label,c.labelName])).entries()];
  const related=all.filter(c=>c.label===relatedType&&c.label!==primary?.label&&(!query||[c.text,c.location,...(job.manifest?.parts.filter(p=>p.id===c.part).map(p=>p.text)||[])].join(' ').includes(query)));
  const names=focus?.label==='PERSON'?all.filter(c=>c.label==='PERSON'&&c.text===focus.text):[];
  const namesKey=focus?personKey(focus):'';
  const people=state.personLabels[namesKey]||['A','B'];
  const needsPeople=names.some(c=>!!state.people[c.id]);
  return <section className="file-connections" id="file-connections" aria-label="원문 개인정보 편집">
    {review&&<div className="connection-review"><strong>연결 확인 · {name(review.primary)}</strong><small>직접 연결한 {reviewed.length}곳 · {reviewIndex>=0?reviewIndex+1:'—'}/{reviewed.length}</small>
      <div className="connection-actions"><button disabled={reviewIndex<=0} onClick={()=>onLocate(reviewed[reviewIndex-1])}>이전 위치</button><button disabled={!reviewed.length||reviewIndex>=reviewed.length-1} onClick={()=>onLocate(reviewed[reviewIndex+1])}>다음 위치</button><button onClick={()=>save({review:null})}>확인 종료</button></div>
    </div>}
    <h3>{focus?focus.labelName+' · '+focus.text:'원문에서 개인정보를 선택하세요'}</h3>
    {focus&&<><small>{focus.location}</small><div className="connection-actions">
      <button disabled={locked||focus.editable===false} onClick={()=>attempt(()=>prepare('partial'))}>부분 가림</button>
      <button disabled={locked||focus.editable===false} onClick={()=>attempt(()=>prepare('full'))}>전체 가림</button>
      <button disabled={locked||!canPseudonymize(focus)} onClick={()=>attempt(()=>prepare('pseudonym'))}>가명 치환</button>
      <button disabled={locked} onClick={()=>attempt(()=>prepare('auto'))}>자동 가림</button>
    </div><label><input type="checkbox" checked={same} disabled={locked} onChange={e=>{setSame(e.target.checked);setPicked(null);setPlan(null);}}/>동일한 내용도 함께 변경</label>
    <small>기본은 한 위치입니다. 파일·사람 연결은 사용자가 직접 지정합니다.</small>
    <div className="connection-actions"><button disabled={locked} onClick={()=>onExclude([focus.id])}>오탐으로 제외</button><button disabled={locked||!state.last} onClick={()=>attempt(undo)}>마지막 처리 취소</button></div>
    {focus.asset&&!focus.imageTextEditable&&<p>이 위치는 영역 가림을 지원합니다. PDF·내장 이미지의 가명 문구 교체는 후속 지원 대상입니다.</p>}
    </>}
    <details open={same||!!scope}><summary>처리 범위 · {selected.length}곳</summary>
      <label>범위<select value={scope} disabled={locked} onChange={e=>{setScope(e.target.value);setSame(false);setPicked(null);setPlan(null);}}><option value="">선택한 한 항목</option>{state.groups.map(g=><option key={g.id} value={g.id}>연결 묶음 · {name(g.primary)}</option>)}</select></label>
      {options.map(c=><label key={c.id}><input type="checkbox" checked={selected.some(v=>v.id===c.id)} disabled={locked} onChange={e=>{const ids=selected.map(v=>v.id);setPicked(e.target.checked?[...ids,c.id]:ids.filter(id=>id!==c.id));setPlan(null);}}/><span>{c.text}<small>{c.location}</small></span><button onClick={()=>onLocate(c)}>위치</button></label>)}
    </details>
    {plan&&<div className="connection-plan" role="region" aria-label="일괄 처리 검토"><strong>적용 전 {Object.keys(plan.choices).length}곳 확인</strong>{Object.entries(plan.choices).map(([id,value])=>{const c=all.find(c=>c.id===id)!;return <p key={id}><small>{c.location}{s.choices[id]?' · 기존 처리 변경':''}</small>{c.text} → {fileReplacement(c,value)}</p>;})}<button disabled={locked} onClick={()=>attempt(()=>commit(plan))}>검토한 위치에 적용</button><button onClick={()=>setPlan(null)}>취소</button></div>}
    <h3>연결 정보 <small>선택 기능</small></h3>
    {focus&&<div className="connection-actions"><button disabled={locked} onClick={()=>attempt(makePrimary)}>이 항목을 주 정보로 지정</button><button disabled={locked||!primary||focus.label===primary.label} onClick={()=>attempt(()=>attach(focus))}>선택한 묶음에 이 항목 추가</button></div>}
    <label>확인할 묶음<select value={editing} disabled={locked} onChange={e=>{setEditing(e.target.value);setOpen(false);}}><option value="">묶음 선택</option>{state.groups.map(g=><option key={g.id} value={g.id}>{name(g.primary)}</option>)}</select></label>
    {group&&<><strong>주 정보 · {name(group.primary)}</strong>{!primary&&<p role="alert">주 정보 위치가 바뀌었습니다. 이 묶음을 삭제하고 다시 지정하세요.</p>}
      <div className="connection-actions"><button disabled={locked||!primary} aria-expanded={open} onClick={()=>attempt(()=>{if(open)setOpen(false);else openRelated();})}>＋ 관련 유형 추가 {open?'접기':''}</button><button disabled={locked||!primary} onClick={()=>inspect(group.id)}>문서에서 연결 확인</button><button disabled={locked} onClick={()=>{save({groups:state.groups.filter(g=>g.id!==group.id),review:state.review===group.id?null:state.review});setEditing('');setOpen(false);}}>묶음 삭제</button></div>
      {open&&primary&&<div className="connection-expand"><label>추가 유형<select value={relatedType} onChange={e=>{setRelatedType(e.target.value);setQuery('');}}><option value="">유형 선택</option>{labelNames.filter(([key])=>key!==primary.label).map(([key,name])=><option key={key} value={key}>{name}</option>)}</select></label>
        {relatedType&&<input type="search" aria-label="관련 정보 검색" placeholder="원문·위치 검색" value={query} onChange={e=>setQuery(e.target.value)}/>}<p>선택 {draft.length}곳</p>
        {related.map(c=><div className="connection-related" key={c.id}><label><input type="checkbox" checked={draft.includes(c.id)} onChange={e=>setDraft(e.target.checked?[...new Set([...draft,c.id])]:draft.filter(id=>id!==c.id))}/>{c.text}</label><small>{c.location}</small><p>{job.manifest?.parts.find(p=>p.id===c.part)?.text.slice(Math.max(0,c.start-50),c.end+50)}</p><button onClick={()=>onLocate(c)}>원문에서 위치 확인</button></div>)}
        {focus&&focus.label!==primary.label&&<button disabled={locked} onClick={()=>setDraft([...new Set([...draft,focus.id])])}>원문에서 선택한 {focus.text} 추가 선택</button>}
        <div className="connection-actions"><button disabled={locked} onClick={()=>attempt(commitRelated)}>선택한 위치 추가</button><button onClick={()=>setOpen(false)}>취소</button></div>
      </div>}
      {connectionMembers(group,all).map(c=><div className="connection-row" key={c.id}><span>{c.text}<small>{c.labelName} · {c.location} · {c.id===group.primary?'주 정보 · ':''}{choiceName(c.id)}</small></span><button onClick={()=>onLocate(c)}>위치</button>{c.id!==group.primary&&<button disabled={locked} onClick={()=>save({groups:state.groups.map(g=>g.id===group.id?{...g,members:g.members.filter(id=>id!==c.id)}:g)})}>빼기</button>}</div>)}
    </>}
    {names.length>1&&focus&&<details><summary>동명이인 구분 · {focus.text} {names.length}곳</summary>
      <label><input type="checkbox" checked={needsPeople} disabled={locked} onChange={e=>attempt(()=>{
        if(names.some(c=>s.choices[c.id]))throw Error('이 이름의 기존 처리 선택을 먼저 취소하세요.');
        const values={...state.people};for(const c of names){if(e.target.checked)values[c.id]='?';else delete values[c.id];}save({people:values});
      })}/>동명이인 있음</label>
      {needsPeople&&<><button disabled={locked} onClick={()=>save({personLabels:{...state.personLabels,[namesKey]:[...people,String(people.length+1)]}})}>사람 추가</button>{names.map(c=><div className="connection-related" key={c.id}><small>{c.location}</small><p>{job.manifest?.parts.find(p=>p.id===c.part)?.text.slice(Math.max(0,c.start-50),c.end+50)}</p><select aria-label={c.location+' 인물 분류'} disabled={locked} value={state.people[c.id]||'?'} onChange={e=>attempt(()=>classify(e.target.value,c.id))}><option value="?">미분류</option>{people.map(p=><option key={p} value={p}>동명이인 {p}</option>)}</select><button onClick={()=>onLocate(c)}>위치 확인</button></div>)}</>}
    </details>}
    {error&&<p role="alert" className="connection-error">{error}</p>}
  </section>;
}
