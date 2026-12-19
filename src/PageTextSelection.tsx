import {useEffect,useMemo,useRef,useState} from 'react';
import type {FileAsset,FilePart,PageTextRange} from './documentTypes';
import type {SourceRange} from './sourceSelection';
import {glyphCaret,nearestGlyph,pageGlyphs,pageRange,rangeBoxes} from './pageSelection';

/** Capture on the image parent so candidate clicks and text drags coexist. */
export function PageTextSelection({asset,parts,ranges,page=0,enabled,onRange,activeRange,resetKey}:{asset:FileAsset;parts:FilePart[];ranges:PageTextRange[];page?:number;enabled:boolean;onRange:(range:SourceRange|null)=>void;activeRange:SourceRange|null;resetKey:string}){
  const overlay=useRef<HTMLDivElement>(null),callback=useRef(onRange);callback.current=onRange;
  const [dragRange,setDragRange]=useState<SourceRange|null|undefined>(undefined);
  const glyphs=useMemo(()=>pageGlyphs(ranges,parts,page),[ranges,parts,page]);
  useEffect(()=>{
    setDragRange(undefined);
    const frame=overlay.current?.parentElement;
    if(!frame||!enabled||!glyphs.length)return;
    let anchor:{part:string;offset:number;x:number;y:number;pointer:number}|null=null;
    let dragged=false,blockClick=false;
    const point=(e:PointerEvent)=>{const r=frame.getBoundingClientRect();return {x:(e.clientX-r.left)*asset.width/r.width,y:(e.clientY-r.top)*asset.height/r.height,tolerance:5*asset.width/r.width};};
    const down=(e:PointerEvent)=>{
      if(e.button!==0||!e.isPrimary)return;
      const p=point(e),g=nearestGlyph(glyphs,p.x,p.y,undefined,p.tolerance);
      anchor=null;dragged=false;blockClick=false;
      if(!g)return;
      anchor={part:g.part,offset:glyphCaret(g,p.x),x:e.clientX,y:e.clientY,pointer:e.pointerId};
      window.getSelection()?.removeAllRanges();e.preventDefault();
    };
    const endpoint=(e:PointerEvent,start:NonNullable<typeof anchor>)=>{
      const p=point(e),g=nearestGlyph(glyphs,p.x,p.y,undefined,p.tolerance);
      return g?.part===start.part?pageRange(start.part,start.offset,glyphCaret(g,p.x)):null;
    };
    const move=(e:PointerEvent)=>{
      if(!anchor||e.pointerId!==anchor.pointer||!(e.buttons&1))return;
      const distance=Math.hypot(e.clientX-anchor.x,e.clientY-anchor.y);
      const range=endpoint(e,anchor);
      if(!dragged&&distance<4&&(!range||distance<1))return;
      dragged=true;if(!frame.hasPointerCapture(e.pointerId))frame.setPointerCapture(e.pointerId);
      setDragRange(range);
      e.preventDefault();e.stopPropagation();
    };
    const up=(e:PointerEvent)=>{
      if(!anchor||e.pointerId!==anchor.pointer)return;
      const distance=Math.hypot(e.clientX-anchor.x,e.clientY-anchor.y);
      const range=endpoint(e,anchor);
      anchor=null;setDragRange(undefined);
      if(dragged||distance>=4||range&&distance>=1){
        blockClick=true;e.preventDefault();e.stopPropagation();callback.current(range);
      }
      dragged=false;
    };
    const click=(e:MouseEvent)=>{if(e.detail&&blockClick){blockClick=false;e.preventDefault();e.stopPropagation();}};
    const cancel=(e:PointerEvent)=>{if(e.pointerId===anchor?.pointer){anchor=null;dragged=false;setDragRange(undefined);}};
    frame.classList.add('page-text-selectable');
    frame.addEventListener('pointerdown',down,true);frame.addEventListener('pointermove',move,true);frame.addEventListener('pointerup',up,true);frame.addEventListener('pointercancel',cancel,true);frame.addEventListener('lostpointercapture',cancel,true);frame.addEventListener('click',click,true);
    return()=>{frame.classList.remove('page-text-selectable');frame.removeEventListener('pointerdown',down,true);frame.removeEventListener('pointermove',move,true);frame.removeEventListener('pointerup',up,true);frame.removeEventListener('pointercancel',cancel,true);frame.removeEventListener('lostpointercapture',cancel,true);frame.removeEventListener('click',click,true);};
  },[asset.width,asset.height,enabled,glyphs,resetKey]);
  const selected=dragRange===undefined?activeRange:dragRange;
  return <div className="page-text-selection" ref={overlay} aria-hidden="true">{enabled&&selected&&rangeBoxes(glyphs,selected).map((b,i)=><span key={i} style={{left:`${b[0]/asset.width*100}%`,top:`${b[1]/asset.height*100}%`,width:`${(b[2]-b[0])/asset.width*100}%`,height:`${(b[3]-b[1])/asset.height*100}%`}}/>)}</div>;
}
