import type {FileCandidate,FileSelection} from './documentTypes';
import type {MaskChoices} from './masking';
import {pseudonymPool} from './pseudonymPool.ts';
export type ConnectionGroup={id:string;primary:string;members:string[]};
export type ConnectionState={
  groups:ConnectionGroup[];people:Record<string,string>;personLabels:Record<string,string[]>;
  aliases:Record<string,string>;bindings:Record<string,string>;review:string|null;
  last?:{before:MaskChoices;applied:MaskChoices};
};
export const EMPTY_CONNECTIONS:ConnectionState={groups:[],people:{},personLabels:{},aliases:{},bindings:{},review:null};
const POOLS:Record<string,string>={PERSON:'성명',PHONE:'전화번호',FAX:'팩스번호',EMAIL:'이메일',ACCOUNT:'계좌번호',CARD:'카드번호',VEHICLE:'차량',EMPLOYEE_ID:'사번',MEDICAL_INSURANCE:'건강보험증번호',PRESCRIPTION_ID:'처방번호'};
export const fingerprint=(c:FileCandidate)=>JSON.stringify([c.part,c.start,c.end,c.text,c.label]);
export const personKey=(c:FileCandidate)=>JSON.stringify([c.label,c.text]);
export const normalizedValue=(label:string,text:string)=>['PHONE','FAX','ACCOUNT','CARD'].includes(label)?text.replace(/[- \t]/g,''):text;
export const canPseudonymize=(c:FileCandidate)=>!!POOLS[c.label]&&c.editable!==false&&(!c.asset||c.imageTextEditable===true);
/** Candidate IDs survive some edits, so validate the source binding too. */
export function validConnections(raw:ConnectionState,candidates:FileCandidate[]):ConnectionState{
  const byId=new Map(candidates.map(c=>[c.id,c]));
  const live=(id:string)=>!!byId.get(id)&&raw.bindings[id]===fingerprint(byId.get(id)!);
  return {...raw,groups:raw.groups.map(g=>({...g,primary:live(g.primary)?g.primary:'',members:g.members.filter(live)})),
    people:Object.fromEntries(Object.entries(raw.people).filter(([id])=>live(id))),
    bindings:Object.fromEntries(candidates.map(c=>[c.id,fingerprint(c)]))};
}
export function connectionMembers(g:ConnectionGroup,candidates:FileCandidate[]){
  return candidates.filter(c=>g.members.includes(c.id));
}
export function sameConnectionValues(base:FileCandidate[],all:FileCandidate[],state:ConnectionState):FileCandidate[]{
  return all.filter(c=>base.some(b=>{
    if(b.label!==c.label||normalizedValue(c.label,b.text)!==normalizedValue(c.label,c.text))return false;
    if(c.id===b.id)return true;
    if(c.label!=='PERSON')return true;
    const person=state.people[b.id],other=state.people[c.id];
    if(person||other)return !!person&&person!=='?'&&person===other;
    return state.groups.filter(g=>g.members.includes(c.id)).every(g=>g.members.includes(b.id));
  }));
}
export function connectionDecoration(c:FileCandidate,selection:FileSelection,output=false){
  if(output||selection.showOutput||selection.draftView!=='original')return {className:'',title:''};
  const state=selection.connections,valid=state?.bindings[c.id]===fingerprint(c);
  const person=valid?state?.people[c.id]:undefined;
  const linked=valid&&state?.groups.some(g=>g.id===state.review&&g.members.includes(c.id));
  return {className:(person&&person!=='?'?' connection-person person-'+(person==='A'?'a':person==='B'?'b':'other'):'')+(linked?' connection-member':''),
    title:(person?' · 동명이인 '+(person==='?'?'미분류':person):'')+(linked?' · 확인 중인 묶음에 연결':'')};
}
export function allocatePseudonyms(candidates:FileCandidate[],all:FileCandidate[],state:ConnectionState,groupId?:string,sourceTexts:string[]=[]){
  const aliases={...state.aliases},values:Record<string,string>={};
  for(const c of candidates){
    if(!canPseudonymize(c))throw Error(c.location+' · '+c.labelName+'은 가명 문구 교체를 지원하지 않습니다.');
    const person=state.people[c.id];
    const identity=c.label==='PERSON'?(person&&person!=='?'?person:groupId||'single:'+c.id):'value';
    const key=JSON.stringify([c.label,normalizedValue(c.label,c.text),identity]);
    if(!aliases[key]){
      const original=new Set(all.filter(v=>v.label===c.label).map(v=>normalizedValue(c.label,v.text)));
      const observed=sourceTexts.map(text=>normalizedValue(c.label,text));
      const used=new Set(Object.values(aliases).map(v=>normalizedValue(c.label,v)));
      const available=pseudonymPool[POOLS[c.label]].filter(v=>!original.has(normalizedValue(c.label,v))&&!used.has(normalizedValue(c.label,v))&&!observed.some(text=>text.includes(normalizedValue(c.label,v))));
      if(!available.length)throw Error(c.labelName+'의 남은 가명이 부족합니다. 선택 범위를 줄이거나 가림을 사용하세요.');
      const random=new Uint32Array(1);crypto.getRandomValues(random);aliases[key]=available[random[0]%available.length];
    }
    values[c.id]=aliases[key];
  }
  return {aliases,values};
}
