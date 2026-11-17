import fs from 'node:fs/promises';
import path from 'node:path';
import os from 'node:os';
import { createRequire } from 'node:module';
import { pathToFileURL } from 'node:url';

// Resolve the public package entry point; never depend on a particular user name.
const bundled = path.join(os.homedir(), '.cache/codex-runtimes/codex-primary-runtime/dependencies/node');
const requireTool = createRequire(path.join(process.env.AGENT_NODE_MODULES || path.join(bundled, 'node_modules'), '_report_loader.cjs'));
const { Workbook, SpreadsheetFile } = await import(pathToFileURL(requireTool.resolve('@oai/artifact-tool')).href);
const reportsDir = path.resolve(process.env.AGENT_REPORTS_DIR || path.join(process.env.AGENT_HOME || path.resolve('local-state'), 'reports'));
const report = JSON.parse((await fs.readFile(path.join(reportsDir, 'latest.json'), 'utf8')).replace(/^\uFEFF/, ''));
if (!Array.isArray(report.messages) || !Array.isArray(report.conversations)) throw new Error('latest.json 缺少 messages/conversations 数组；Excel 未更新。');

const text = value => value == null ? '' : Array.isArray(value) ? value.map(text).filter(Boolean).join('；') : typeof value === 'object' ? JSON.stringify(value) : String(value);
const role = person => person?.role_label || ({ employee: '公司员工', supplier: '供应商', unknown: '待确认', system: '系统记录' }[person?.role]) || '待确认';
const people = list => (list || []).map(p => `${p.name || p.id || '未标注'}（${role(p)}）`).join('、');
const channel = c => c.channel_label || ({ direct: '私聊', group: '群聊', forwarded_record: '转发聊天记录', system: '系统记录' }[c.channel || c.kind]) || '待确认';
const kind = value => ({text:'文字',image:'图片',file:'文件',video:'视频',voice:'语音',mixed:'图文混合',chatrecord:'转发聊天记录',ChatRecordText:'文字',ChatRecordImage:'图片',ChatRecordFile:'文件',ChatRecordVideo:'视频',ChatRecordVoice:'语音',agree:'同意存档',disagree:'不同意存档'}[value] || value || '未知');
const excelTime = value => {
  if (value == null || value === '' || value === 0) return null;
  const ms = typeof value === 'number' ? value : Date.parse(value);
  if (!Number.isFinite(ms)) throw new Error(`无法解析消息时间：${value}`);
  // Excel dates have no timezone: store Shanghai wall time, independent of host TZ.
  return (ms + 8 * 3600000) / 86400000 + 25569;
};
const timestampText = value => value == null || value === '' ? '' : typeof value === 'number' ? new Date(value).toISOString() : String(value);
const msgKey = (msgid, nestedPath = '$') => JSON.stringify([String(msgid), nestedPath]);
const personIndex = new Map();
for (const p of report.participant_directory?.people || []) {
  for (const name of [p.id, p.name, ...(p.aliases || [])]) if (name) personIndex.set(name.toLowerCase(), p);
}
const resolvePerson = name => personIndex.get(String(name || '').toLowerCase()) || {name:name || '未标注',role:'unknown'};
const classified = report.conversations.flatMap(c => (c.messages || []).map(m => ({...m, _conversation:c})));
const byMessage = new Map();
for (const m of classified) {
  const key = msgKey(m.source_msgid, m.path || '$');
  if (byMessage.has(key)) throw new Error(`重复的分类消息键：${key}`);
  byMessage.set(key, m);
}
const mainById = new Map(report.messages.map(m => [m.msgid, m]));
const rawNested = report.messages.flatMap(parent => (parent.nested || []).filter(m => m.path !== '$').map(m => ({...m,_parent:parent})));

// One physical attachment appears once in the index, even if several forwarded
// containers refer to it. Per-message attachment IDs preserve every association.
const assets = new Map();
const attachmentKey = a => a.file_path ? `path:${path.resolve(a.file_path).toLowerCase()}` : a.sdk_file_id ? `sdk:${a.sdk_file_id}` : `mention:${a.filename || a.file_name || ''}`;
const idsByMessage = new Map();
function addAsset(a, m, conversationName) {
  const key = attachmentKey(a);
  let entry = assets.get(key);
  if (!entry) {
    entry = {...a,id:`附件${String(assets.size+1).padStart(3,'0')}`,filename:a.file_name || a.filename || (a.file_path ? path.basename(a.file_path) : '未命名文件'),refs:new Map()};
    assets.set(key, entry);
  }
  const keyMessage = msgKey(m.source_msgid, m.path || '$');
  const ids = idsByMessage.get(keyMessage) || new Set();
  ids.add(entry.id); idsByMessage.set(keyMessage, ids);
  if (!entry.refs.has(keyMessage)) entry.refs.set(keyMessage,{conversation:conversationName || '未分组',sender:m.sender?.name || '未标注',role:role(m.sender),msgid:m.source_msgid,path:m.path || '$'});
}
for (const m of classified) {
  for (const a of m.media || []) addAsset(a,m,m._conversation.display_name);
  for (const a of m.file_mentions || []) addAsset(a,m,m._conversation.display_name);
}
for (const m of report.messages) {
  const known = byMessage.get(msgKey(m.msgid));
  const ref = known || {source_msgid:m.msgid,path:'$',sender:resolvePerson(m.from)};
  for (const a of m.media || []) addAsset(a,ref,known?._conversation.display_name || '主消息附件');
}

function imageSize(bytes) {
  if (bytes.subarray(0,8).equals(Buffer.from([137,80,78,71,13,10,26,10]))) return {width:bytes.readUInt32BE(16),height:bytes.readUInt32BE(20),mime:'image/png'};
  if (bytes.subarray(0,3).toString() === 'GIF') return {width:bytes.readUInt16LE(6),height:bytes.readUInt16LE(8),mime:'image/gif'};
  if (bytes[0]===255 && bytes[1]===216) {
    let pos=2;
    while (pos+4 < bytes.length) {
      if(bytes[pos]!==255){pos++;continue;}
      const marker=bytes[pos+1];
      if(marker===216 || marker===217){pos+=2;continue;}
      const size=bytes.readUInt16BE(pos+2);
      if([192,193,194,195,197,198,199,201,202,203,205,206,207].includes(marker)) return {width:bytes.readUInt16BE(pos+7),height:bytes.readUInt16BE(pos+5),mime:'image/jpeg'};
      if(size<2)break;
      pos+=size+2;
    }
  }
  throw new Error('此图片格式暂不支持内嵌预览，请打开原件');
}
for (const a of assets.values()) {
  a.state = a.error ? '下载失败' : a.file_path ? '文件不存在' : '仅提到文件名，未取得文件';
  a.previewState='';
  if (!a.file_path) continue;
  try {
    const stat=await fs.stat(a.file_path);
    if (!stat.isFile()) throw new Error('路径不是文件');
    a.state='已保存'; a.size=stat.size;
    a.openPath=path.relative(reportsDir,path.resolve(a.file_path)).replaceAll('\\','/');
    if (a.media_type==='image') {
      try { const bytes=await fs.readFile(a.file_path); a.picture={...imageSize(bytes),data:bytes}; a.previewState='已内嵌'; }
      catch(error) { a.previewState=error.message; }
    }
  } catch (error) { a.error=`本地文件不可读：${error.code || error.message}`; }
}
const assetList=[...assets.values()];
const pictures=assetList.filter(a=>a.picture);
const attachmentIds = (msgid,nestedPath='$') => [...(idsByMessage.get(msgKey(msgid,nestedPath)) || [])].join('、');
const classificationText = m => (m.evidence || []).some(e=>/推断|沿用|继承/.test(e)) ? '含上下文推断' : role(m.sender)==='待确认' ? '待确认' : '已有身份依据';

function messageRow(m, extra={}) {
  return {conversation:m._conversation?.display_name || extra.conversation || '未分组',time:excelTime(m.time || m.msgtime),sender:m.sender?.name || '未标注',role:role(m.sender),content:m.text || '',type:kind(m.msgtype),direction:m.direction_label || '待确认',recipients:people(m.recipients),attachments:attachmentIds(m.source_msgid,m.path || '$'),identity:classificationText(m),evidence:text(m.evidence),source_seq:m.source_seq ?? mainById.get(m.source_msgid)?.seq ?? null,msgid:m.source_msgid,path:m.path || '$',depth:m.depth ?? 0,channel:channel(m._conversation || {}),conversation_id:m.conversation_id || '',original_time:timestampText(m.time || m.msgtime),original_sender:m.raw?.sender || m.raw?.from || '',unresolved:text(m.unresolved_mentions),...extra};
}
const conversationDetails=classified.map(m=>messageRow(m));
const mainRows=report.messages.map(m=>{
  const known=byMessage.get(msgKey(m.msgid));
  const c=known?._conversation || report.conversations.find(c=>(c.source_msgids || []).includes(m.msgid));
  const rawRoot=(m.nested || []).find(n=>n.path==='$');
  const sender=known?.sender || resolvePerson(m.from || rawRoot?.sender);
  return messageRow(known || {source_msgid:m.msgid,source_seq:m.seq,time:m.time,sender,msgtype:m.msgtype,text:m.text,raw:{from:m.from},_conversation:c,evidence:['原始主消息 from 字段及人员名录']}, {content:known?.text || m.text || '',original_sender:m.from || rawRoot?.sender || '',nested_count:(m.nested || []).filter(n=>n.path!=='$').length,roomid:m.roomid || '',content_note:m.msgtype==='chatrecord' ? '转发摘要；完整记录见“嵌套消息”' : ''});
});
const nestedRows=rawNested.map(raw=>{
  const parent=raw._parent;
  const known=byMessage.get(msgKey(parent.msgid,raw.path));
  if(known) return messageRow(known,{original_sender:raw.sender || '',original_content:raw.text || ''});
  const c=report.conversations.find(c=>(c.source_msgids || []).includes(parent.msgid));
  return messageRow({source_msgid:parent.msgid,source_seq:parent.seq,path:raw.path,depth:raw.depth,msgtime:raw.msgtime,msgtype:raw.msgtype,text:raw.text || '',sender:resolvePerson(raw.sender),_conversation:c,evidence:['此原始嵌套节点未产生独立分类结果，保留原始内容']},{original_sender:raw.sender || '',original_content:raw.text || ''});
});
// Preserve new classification-only segments if a future parser splits one source node.
const nestedKeys=new Set(rawNested.map(m=>msgKey(m._parent.msgid,m.path)));
for(const m of classified.filter(m=>m.path!=='$')) if(!nestedKeys.has(msgKey(m.source_msgid,m.path))) nestedRows.push(messageRow(m));
nestedRows.sort((a,b)=>a.source_seq-b.source_seq || a.path.localeCompare(b.path,'en',{numeric:true}));

const columns = {
  conversation:['会话名称',20],time:['时间（北京时间）',27,'date'],sender:['发送者',24],role:['身份',14],content:['消息内容',80],type:['消息类型',18],direction:['沟通方向',27],recipients:['接收者 / @对象',35],attachments:['附件编号',24],identity:['身份标注',20],evidence:['判断依据',56],source_seq:['来源序号',12,'number'],msgid:['原始消息 ID',42],path:['嵌套路径',48],depth:['嵌套层级',12,'number'],channel:['沟通渠道',22],conversation_id:['会话 ID',36],original_time:['原始时间 / 时区',32],original_sender:['存档原始发送者',24],unresolved:['待确认名称',28],nested_count:['原始嵌套节点数',18,'number'],roomid:['群聊 ID',32],content_note:['内容说明',40],original_content:['存档原始文字',80],
};
const messageColumns=['conversation','time','sender','role','content','type','direction','recipients','attachments','identity','evidence','source_seq','msgid','path','depth','channel','conversation_id','original_time','original_sender','unresolved'];
let tableCounter=0;
const letter=n=>{let out='';for(n++;n;n=Math.floor((n-1)/26))out=String.fromCharCode(65+(n-1)%26)+out;return out;};
const literal=value=>typeof value==='string' && value.startsWith('=') ? `'${value}` : value ?? null;
const charWidth=c=>c.charCodeAt(0)>255 ? 2 : 1;
function wrapCount(value,width) {return String(value ?? '').split('\n').reduce((sum,line)=>sum+Math.max(1,Math.ceil([...line].reduce((a,c)=>a+charWidth(c),0)/Math.max(8,width-3))),0);}
// Excel has a 32767-character cell and 409.5-point row limit. Split only display
// rows when needed; keep the message key and all speaker metadata on every part.
function splitText(value,width) {
  if(typeof value!=='string')return [value];
  const chunks=[];let chunk='',lines=1,current=0;
  for(const c of value){
    const next=c==='\n' ? lines+1 : current+charWidth(c)>width-3 ? lines+1 : lines;
    if((next>26 || chunk.length+c.length>32000) && chunk){chunks.push(chunk);chunk='';lines=1;current=0;}
    chunk+=c;
    if(c==='\n'){lines++;current=0;}else{if(current+charWidth(c)>width-3){lines++;current=0;}current+=charWidth(c);}
  }
  chunks.push(chunk);return chunks;
}
function table(wb,name,specs,rows,opts={}) {
  const sheet=wb.worksheets.add(name);sheet.showGridLines=false;
  const parts=rows.map(row=>specs.map(([key,,width,type])=>type==='date'||type==='number'||type==='link' ? [row[key]] : splitText(text(row[key]),width)));
  const segmented=parts.some(p=>p.some(c=>c.length>1));
  const fullSpecs=segmented ? [...specs,['part','显示分段',12]] : specs;
  const expanded=[];
  parts.forEach((parts,index)=>{const count=Math.max(1,...parts.map(p=>p.length));for(let i=0;i<count;i++)expanded.push({row:rows[index],values:[...parts.map(p=>p.length===1?p[0]:(p[i]??'')),...(segmented?[`${i+1}/${count}`]:[])]});});
  if(expanded.length>1048575)throw new Error(`${name} 超过 Excel 行数限制`);
  const height=Math.max(1,expanded.length+1);
  const used=sheet.getRangeByIndexes(0,0,height,fullSpecs.length);
  used.format={font:{name:'Microsoft YaHei',size:10,color:'#25354A'},verticalAlignment:'top',wrapText:true};
  fullSpecs.forEach(([,label,width,type],i)=>{
    const range=sheet.getRangeByIndexes(0,i,height,1);range.format.columnWidth=width;
    if(expanded.length)sheet.getRangeByIndexes(1,i,expanded.length,1).setNumberFormat(type==='date'?'yyyy-mm-dd hh:mm:ss.000':type==='number'?'#,##0':'@');
  });
  used.values=[fullSpecs.map(s=>s[1]),...expanded.map(e=>e.values.map(literal))];
  if(rows.length && opts.filter!==false){const t=sheet.tables.add(`A1:${letter(fullSpecs.length-1)}${height}`,true,`ReportTable${++tableCounter}`);t.showFilterButton=true;}
  const header=sheet.getRangeByIndexes(0,0,1,fullSpecs.length);
  header.format={fill:'#234C72',font:{name:'Microsoft YaHei',size:10,bold:true,color:'#FFFFFF'},horizontalAlignment:'center',verticalAlignment:'center',wrapText:true,rowHeight:32};
  expanded.forEach((entry,r)=>{
    const lines=Math.max(...entry.values.map((v,i)=>fullSpecs[i][3]==='date'?1:wrapCount(v,fullSpecs[i][2])));
    sheet.getRangeByIndexes(r+1,0,1,fullSpecs.length).format.rowHeight=Math.min(409,Math.max(30,lines*14+10));
    specs.forEach(([key,,width,type],c)=>{
      if(type==='link' && entry.row[key]){
        const uri=String(entry.row[key]).replaceAll('"','""');
        const friendly=(key==='previewLink'?'查看图片':'打开原件');
        const cell=sheet.getCell(r+1,c);cell.setNumberFormat('General');cell.formulas=[[`=HYPERLINK("${uri}","${friendly}")`]];cell.format.font.color='#1565B0';
      }
    });
  });
  const roleIndex=specs.findIndex(s=>s[0]==='role');
  if(expanded.length && roleIndex>=0){const r=sheet.getRangeByIndexes(1,roleIndex,expanded.length,1);r.conditionalFormats.add('containsText',{text:'供应商',format:{fill:'#FFF1D6'}});r.conditionalFormats.add('containsText',{text:'公司员工',format:{fill:'#E7F2EA'}});r.conditionalFormats.add('containsText',{text:'待确认',format:{fill:'#FCE8E6'}});}
  sheet.freezePanes.freezeRows(1);
  return {sheet,expanded,segmented};
}
const specsFor=keys=>keys.map(key=>[key,...columns[key]]);
function addMedia(wb) {
  const galleryRows=pictures.map(a=>({id:a.id,filename:a.filename,preview:'',openPath:a.openPath,state:a.previewState}));
  const previewRow=new Map(pictures.map((a,i)=>[a.id,i+2]));
  const indexRows=assetList.map(a=>({id:a.id,type:kind(a.media_type || '文件名引用'),filename:a.filename,openPath:a.openPath || '',previewLink:previewRow.has(a.id)?`#'图片预览'!A${previewRow.get(a.id)}`:'',state:a.state,size:a.size ?? a.byte_size ?? null,previewState:a.previewState,error:a.error || a.reason || '',refCount:a.refs.size,conversations:[...new Set([...a.refs.values()].map(r=>r.conversation))].join('、'),senders:[...new Set([...a.refs.values()].map(r=>`${r.sender}（${r.role}）`))].join('、'),file_path:a.file_path || '',sourceRefs:[...a.refs.values()].map(r=>`${r.msgid} | ${r.path}`).join('\n')}));
  table(wb,'附件索引',[['id','附件编号',14],['type','类型',16],['filename','文件名',54],['openPath','打开原件',18,'link'],['previewLink','图片预览',18,'link'],['state','文件状态',32],['size','大小（字节）',18,'number'],['refCount','引用次数',14,'number'],['conversations','来源会话',28],['senders','引用节点的发言人',42],['previewState','预览状态',36],['error','未取得原因',46],['file_path','本地原件路径',70],['sourceRefs','来源消息 ID / 嵌套路径',80]],indexRows);
  const gallery=table(wb,'图片预览',[['id','附件编号',14],['filename','文件名',50],['preview','图片预览（原比例）',38],['openPath','打开原件',18,'link'],['state','预览状态',18]],galleryRows,{filter:false}).sheet;
  pictures.forEach((a,i)=>{
    const maxW=245,maxH=190;const scale=Math.min(maxW/a.picture.width,maxH/a.picture.height,1);
    gallery.getRangeByIndexes(i+1,0,1,5).format.rowHeight=160;
    gallery.images.add({dataUrl:`data:${a.picture.mime};base64,${a.picture.data.toString('base64')}`,anchor:{from:{row:i+1,col:2,rowOffsetPx:8,colOffsetPx:8},extent:{widthPx:a.picture.width*scale,heightPx:a.picture.height*scale}}});
  });
}
function addNotes(wb,grouped){
  const noteRows=[
    ['用途',grouped?'先看会话总览，再到消息明细筛选会话名称。':'主消息保留接收的外层消息；转发内部内容按原始节点列入嵌套消息。'],
    ['数据时间',new Date(Date.parse(report.generated_at)+8*3600000).toISOString().replace('T',' ').replace('Z','')+'（北京时间）'],
    ['本次转换时间',new Date(Date.now()+8*3600000).toISOString().replace('T',' ').replace('Z','')+'（北京时间）'],
    ['数据范围',`现有测试存档；${report.messages.length} 条主消息，${rawNested.length} 个原始嵌套节点，${classified.length} 条分类结果，${report.conversations.length} 个会话。此次转换不拉取新消息。`],
    ['时间核对','时间列按北京时间保存为可排序的日期；原始时间和时区另列保留。'],
    ['身份核对','公司员工、供应商、待确认沿用现有结果。含上下文推断的发言在“身份标注 / 判断依据”中明确列出。'],
    ['长消息','超过单行可显示长度的内容拆成显示分段；相同消息 ID 和嵌套路径仍是一条消息。按分段顺序拼接可还原原文。'],
    ['图片与文件',`${assetList.length} 个附件/文件名条目，${pictures.length} 张图片内嵌预览。附件按实际文件去重；引用次数包含转发容器。`],
    ['附件位置','附件链接相对于 reports 目录。换电脑核对原件时，请连同 data/media 目录一起复制并保持目录结构；内嵌图片可随 Excel 单独查看。'],
    ['SOP状态','SOP结果是已有测试执行状态的转存，不表示完整智能体已完成对应业务步骤。'],
    ['来源','latest.json；消息 ID、来源序号、嵌套路径可用于逐条回查。'],
  ].map(([item,value])=>({item,value}));
  table(wb,'核对说明',[['item','项目',24],['value','说明',108]],noteRows,{filter:false});
}
function addSop(wb){
  const status={completed:'已有测试结果',requires_human:'需人工处理',blocked:'缺少前置条件',pending:'待执行'};
  const rows=(report.flow || []).map(s=>({seq:s.seq,title:s.title,automation:({auto:'自动',assisted:'人机协作',human:'人工'}[s.automation_level] || s.automation_level),status:status[s.status] || s.status,evidence:s.evidence || '',note:s.note || '',originalStatus:s.status,source:text(s.source_msgids),checks:text(s.checks)}));
  table(wb,'SOP结果',[['seq','执行顺序',12,'number'],['title','SOP步骤',38],['automation','自动化级别',18],['status','当前测试状态',24],['evidence','证据 / 待补充内容',66],['note','备注',48],['originalStatus','原始状态值',26],['source','关联消息 ID',60],['checks','已有规则检查',60]],rows);
}
function addSkuChecks(wb) {
  const rows = [];
  for (const sku of new Set(report.sku_candidates || [])) {
    const value = String(sku).trim();
    if (!value) continue;
    const evidence = conversationDetails.filter(message => String(message.content || '').includes(value));
    const attachments = assetList.filter(asset => String(asset.filename || '').includes(value));
    rows.push({
      sku: value,
      messages: evidence.map(message => message.source_seq).filter(Boolean).join('、'),
      files: attachments.map(asset => asset.filename).join('、'),
      status: evidence.length || attachments.length ? '证据待复核' : '待补充证据'
    });
  }
  table(wb, 'SKU核对', [['sku','SKU',25],['messages','消息序号',40],
    ['files','相关附件',56],['status','复核状态',28]], rows);
}
function createWorkbook(grouped){
  const wb=Workbook.create();
  if(grouped){
    const rows=report.conversations.map(c=>({name:c.display_name,channel:channel(c),role:c.role_label,participants:people(c.participants),count:(c.messages || []).length,start:excelTime(c.first_time),end:excelTime(c.last_time),unknown:text(c.unresolved_mentions),id:c.conversation_id}));
    table(wb,'会话总览',[['name','会话名称',23],['channel','沟通渠道',22],['role','会话身份概况',24],['participants','参与者（身份）',76],['count','分类消息数',16,'number'],['start','最早时间（北京时间）',27,'date'],['end','最晚时间（北京时间）',27,'date'],['unknown','待确认名称',30],['id','会话 ID',42]],rows);
    table(wb,'消息明细',specsFor(messageColumns),conversationDetails);
  }else{
    table(wb,'主消息',specsFor([...messageColumns,'nested_count','roomid','content_note']),mainRows);
    table(wb,'嵌套消息',specsFor([...messageColumns,'original_content']),nestedRows);
  }
  addMedia(wb);addSkuChecks(wb);addSop(wb);addNotes(wb,grouped);
  wb.worksheets.setActiveWorksheet(grouped?'消息明细':'主消息');
  wb.recalculate();return wb;
}

await fs.mkdir(reportsDir,{recursive:true});
const filenames=['conversations.xlsx','all_messages.xlsx'];
for(const [i,filename] of filenames.entries()){
  const wb=createWorkbook(i===0);
  const errors=await wb.inspect({kind:'match',searchTerm:'#REF!|#DIV/0!|#VALUE!|#NAME\\?|#NUM!|#NULL!',options:{useRegex:true,maxResults:10},maxChars:1500});
  console.log(`${filename} validation: ${errors.ndjson}`);
  const overview=await wb.inspect({kind:'sheet',include:'id,name',maxChars:2600});console.log(overview.ndjson);
  const output=await SpreadsheetFile.exportXlsx(wb);
  const temporary=path.join(reportsDir,`.${filename}.tmp`);
  await output.save(temporary);
  await fs.rename(temporary,path.join(reportsDir,filename));
}
console.log(JSON.stringify({outputs:filenames.map(f=>path.join(reportsDir,f)),main:mainRows.length,rawNested:rawNested.length,exportedNested:nestedRows.length,classified:conversationDetails.length,attachments:assetList.length,embeddedImages:pictures.length,missingFiles:assetList.filter(a=>a.file_path && a.state!=='已保存').length},null,2));
