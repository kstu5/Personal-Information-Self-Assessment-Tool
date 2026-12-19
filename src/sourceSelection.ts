export type SourceRange={part:string;start:number;end:number};
export type SourceAnchor={node:Node;offset:number;x:number;y:number;pointerId:number};
const segmenter=new Intl.Segmenter('ko',{granularity:'grapheme'});

function sourcePart(node:Node){
  return (node.nodeType===Node.ELEMENT_NODE?node as Element:node.parentElement)?.closest<HTMLElement>('[data-source-part]');
}

export function sourceCaret(root:HTMLElement,x:number,y:number):Range|null {
  const hit=document.elementFromPoint(x,y)?.closest<HTMLElement>('[data-source-part]');
  if(!hit||!root.contains(hit)||hit.dataset.sourceSelectable!=='true')return null;
  const position=document.caretPositionFromPoint?.(x,y);
  const range=position?document.createRange():document.caretRangeFromPoint?.(x,y);
  if(position){range!.setStart(position.offsetNode,position.offset);range!.collapse(true);}
  if(!range)return null;
  return sourcePart(range.startContainer)===hit?range:null;
}

export function beginSourceDrag(root:HTMLElement,event:PointerEvent):SourceAnchor|null {
  if(event.button!==0||!event.isPrimary)return null;
  const caret=sourceCaret(root,event.clientX,event.clientY);
  if(!caret)return null;
  event.preventDefault();
  window.getSelection()?.removeAllRanges();
  return {node:caret.startContainer,offset:caret.startOffset,x:event.clientX,y:event.clientY,pointerId:event.pointerId};
}

/** Keep the DOM selection within one source part and use the release point too. */
export function updateSourceDrag(root:HTMLElement,anchor:SourceAnchor,event:PointerEvent):SourceRange|null {
  if(event.pointerId!==anchor.pointerId||!root.contains(anchor.node))return null;
  const selection=window.getSelection();
  const end=sourceCaret(root,event.clientX,event.clientY);
  if(!selection||!end||sourcePart(anchor.node)!==sourcePart(end.startContainer)||
      Math.hypot(event.clientX-anchor.x,event.clientY-anchor.y)<1){
    selection?.removeAllRanges();
    return null;
  }
  selection.setBaseAndExtent(anchor.node,anchor.offset,end.startContainer,end.startOffset);
  return readSourceRange(root,selection);
}

/** DOM Range offsets and candidate offsets both use UTF-16 code units. */
export function readSourceRange(root:HTMLElement,selection:Selection|null):SourceRange|null {
  if(!selection||selection.isCollapsed||selection.rangeCount!==1)return null;
  const range=selection.getRangeAt(0);
  const first=sourcePart(range.startContainer),last=sourcePart(range.endContainer);
  if(!first||first!==last||!root.contains(first)||first.dataset.sourceSelectable!=='true')return null;
  const prefix=range.cloneRange();prefix.selectNodeContents(first);prefix.setEnd(range.startContainer,range.startOffset);
  const start=prefix.toString().length,end=start+range.toString().length;
  return end>start?{part:first.dataset.sourcePart!,start,end}:null;
}

export function wholeSourceRange(text:string,range:SourceRange):SourceRange|null {
  if(range.start<0||range.end>text.length||range.start>=range.end)return null;
  const segments=segmenter.segment(text);
  const first=segments.containing(range.start),last=segments.containing(range.end-1);
  if(!first||!last)return null;
  const start=first.index,end=last.index+last.segment.length;
  return text.slice(start,end).trim()?{part:range.part,start,end}:null;
}

export function rangeConflict(range:SourceRange,candidates:{id:string;part:string;start:number;end:number}[],replaceId?:string):boolean {
  return candidates.some(c=>c.id!==replaceId&&c.part===range.part&&range.start<c.end&&c.start<range.end);
}

export function showSourceRange(element:HTMLElement,start:number,end:number):void {
  if(element.dataset.sourceSelectable!=='true')return;
  const walker=document.createTreeWalker(element,NodeFilter.SHOW_TEXT);
  const range=document.createRange();let pos=0,started=false,node:Node|null;
  while((node=walker.nextNode())){
    const length=node.textContent?.length||0;
    if(!started&&start<=pos+length){range.setStart(node,start-pos);started=true;}
    if(started&&end<=pos+length){range.setEnd(node,end-pos);const selection=window.getSelection();selection?.removeAllRanges();selection?.addRange(range);return;}
    pos+=length;
  }
}
