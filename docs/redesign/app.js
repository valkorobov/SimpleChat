const $ = id => document.getElementById(id)
const root = document.documentElement
const system = matchMedia('(prefers-color-scheme: dark)')
const desktop = matchMedia('(min-width: 840px)')
const paths = {
  brand:'M21 11a9 8 0 0 1-12 7.6L3 21l1.5-5.3A9 8 0 1 1 21 11ZM8 10h8m-8 4h5',
  sliders:'M3 7h3m5 0h10M3 17h10m5 0h3M6 7a2.5 2.5 0 1 0 5 0 2.5 2.5 0 1 0-5 0m7 10a2.5 2.5 0 1 0 5 0 2.5 2.5 0 1 0-5 0',
  back:'M15 4l-8 8 8 8', arrow:'m9 6 6 6-6 6', close:'M6 6l12 12M6 18 18 6',
  plus:'M12 4v16M4 12h16', up:'M12 20V4m-7 7 7-7 7 7', down:'M12 4v16m7-7-7 7-7-7',
  compose:'M14 4H6a3 3 0 0 0-3 3v11a3 3 0 0 0 3 3h11a3 3 0 0 0 3-3v-8M9 15l.5-3.5L19 2a2 2 0 0 1 3 3l-9.5 9.5Z',
  search:'M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0zm-2 5 6 6',
  info:'M3 12a9 9 0 1 1 18 0 9 9 0 1 1-18 0ZM11 11h1v5m-1 0h2m-1-9v.4',
  smile:'M2.5 12a9.5 9.5 0 1 1 19 0 9.5 9.5 0 1 1-19 0ZM9 10v.4m6-.4v.4M8 14q4 5 8 0',
  pin:'m3 21 6-6m1-12 11 11m-2-2-4 4-1 5L3 10l5-1 4-4',
  shield:'M12 2 3.5 5v6Q4 18 12 22q8-4 8.5-11V5ZM8 12l3 3 5-6',
  mute:'M3 3l18 18M6 6q-1 1-1 6l-2 5h14m-7 3q2 2 4 0M9 4a7 7 0 0 1 10 6v3',
  bell:'M12 3q7 0 7 9l2 5H3l2-5q0-9 7-9Zm-2 17q2 2 4 0',
  check:'m4 12 5 5L20 6',file:'M5 2h9l5 5v15H5ZM14 2v6h5M9 12h6m-6 4h4',
  sun:'M7 12a5 5 0 1 1 10 0 5 5 0 1 1-10 0ZM12 1v2m0 18v2M1 12h2m18 0h2M4 4l1.5 1.5m13 13L20 20M4 20l1.5-1.5m13-13L20 4',
  moon:'M10 3A9.2 9.2 0 1 0 21 14 8.4 8.4 0 0 1 10 3Z',
  system:'M2.5 12a9.5 9.5 0 1 1 19 0 9.5 9.5 0 1 1-19 0ZM12 3v18m0-16 4 2m-4 1 6 2m-6 1 7 2m-7 1 6 2m-6 1 4 2',
  text:'M2 19 7 5l5 14M4 14h6m5 0q1-4 5-2v7m0-4q-7 0-5 3 1 2 5 0',
  net:'M2 8q10-8 20 0M5 12q7-6 14 0M8 16q4-3 8 0m-4 4v.2',
  key:'M2 5h20v14H2ZM5 9h.4m3 0h.4m3 0h.4m3 0h.4m3 0h.4M6 12h.4m3 0h.4m3 0h.4m3 0h.4m-8 4h8',
  photo:'M3 4h18v16H3ZM3 17l7-7 5 5 3-3 3 3M16 8v.3',
  old:'M4 5v5h5m-5 0a8.6 8.6 0 1 1 1 7M12 7v5l4 2',
  group:'M3 20q0-6 6-6t6 6M5 8a4 4 0 1 1 8 0 4 4 0 1 1-8 0ZM16 5q6 3 0 6m1 3q5 1 5 6',
}
const icon = name => `<svg aria-hidden="true" viewBox="0 0 24 24"><path d="${paths[name]}"/></svg>`
const text = s => s.replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;')
for (const el of document.querySelectorAll('[data-icon]')) el.insertAdjacentHTML('afterbegin',icon(el.dataset.icon))
const themes={system:'Системная',sun:'Светлая',moon:'Тёмная'}
function theme(key) {
  root.dataset.theme=key
  root.toggleAttribute('data-dark', key==='moon'||key==='system'&&system.matches)
  for(const btn of $('themes').children) btn.setAttribute('aria-pressed', btn.dataset.key===key)
}
for (const [key,label] of Object.entries(themes)) {
  const b=document.createElement('button')
  b.dataset.key=key
  b.title=label
  b.setAttribute('aria-label',label)
  b.innerHTML=icon(key)
  b.onclick=()=>theme(key)
  $('themes').append(b)
}
theme('system')
system.onchange=()=>theme(root.dataset.theme)
const historyLines=[
  'Как насчёт поездки в горы?', 'Отличная идея. Когда поедем?',
  'Можно уже в пятницу, если у тебя получится уйти пораньше.',
  'После обеда свободен. Поедем на машине?', 'Да, заберу тебя из дома.',
  'Возьму фотоаппарат. Там сейчас должно быть очень красиво!',
  'Хочу пройти по тропе вокруг озера.', 'Поищу маршрут и пришлю вечером.',
  'Там есть прокат лодок, кстати.', 'Тогда обязательно покатаемся!',
  'Посмотрим, какая будет погода.', 'Прогноз хороший, дождя не обещают.',
]
const chats=[
  ['Анна Соколова',1,'Как тебе такое место?', '14:32',0,'@anna',true],
  ['Выходные в горах',0,'Олег: Беру палатку и горелку', '14:21',4,'6 участников',true],
  ['Михаил Левин',2,'Договорились, до завтра!', '13:58',2,'@misha'],
  ['Дарья Ветрова',3,'Отправила фотографии с прогулки', '12:46',0,'@darya'],
  ['Команда студии',7,'Иван: Встречу перенесли на 16:00', '11:20',3,'12 участников',false,true],
  ['Алексей Орлов',4,'Спасибо за помощь!', '10:17',0,'@aleksey'],
  ['Мама',6,'Как добрались?', 'Вчера',0,'@mama'],
  ['SimpleChat Security',-1,'Новый вход в аккаунт', 'Вчера',0,'Системный чат'],
  ['Виктор Борисов',5,'Вы: Всё получилось', 'Вчера',0,'@victor'],
  ['Книжный клуб',-2,'Мария: Обсуждаем в среду', 'Пн',0,'18 участников'],
  ['Мария',-3,'Записала. До встречи!', 'Пн',0,'@maria'],
  ['Беговой клуб',-4,'Сергей: Стартуем в 8 утра', 'Вс',0,'25 участников'],
].map(([name,img,preview,time,count,detail,pinned,muted],id)=>({
  id,name,img,preview,time,count,detail,pinned,muted,draft:'',messages:[{body:preview,time}]
}))
const anna=chats[0]
anna.messages=[
  ...historyLines.map((body,i)=>({body,mine:i%2,time:'18:'+String(10+i*2)})),
  {body:'Привет! Нашла вариант для нашей поездки.',time:'14:26'},
  {body:'Показывай!',time:'14:27',mine:true},
  {body:'Домик прямо у озера. А за ним горы!',time:'14:30',photo:true,heart:true},
  {body:'Красота! Это в Доломитах?',time:'14:31',mine:true},
  {body:'Да, на озере Брайес. На выходные ещё есть места.',time:'14:32'},
  {body:anna.preview,time:'14:32'}
]
let chat, offline=false, keyboard=false, toastTimer, holdTimer, hold=false
const feed=$('feed'), draft=$('draft'), sheet=$('sheet'), rows=$('rows')
const pic = c => c.img>=0 ? `<img class="avatar" alt="" src="${photos[c.img]}">` :
  `<span class="avatar">${c.img===-1?icon('shield'):text(c.name.split(' ').map(x=>x[0]).join('').slice(0,2))}</span>`
$('settings').innerHTML=pic({img:8})
function notify(message) {
  clearTimeout(toastTimer)
  $('notice').textContent=message
  $('notice').hidden=false
  toastTimer=setTimeout(()=>$('notice').hidden=true,2400)
}
function renderList() {
  const q=$('search').value.trim().toLowerCase()
  rows.replaceChildren()
  const matches=chats.filter(c=>(c.name+' '+c.detail).toLowerCase().includes(q))
  matches.sort((a,b)=>Number(!!b.pinned)-Number(!!a.pinned)||(b.order||0)-(a.order||0))
  for (const c of matches) {
    const row=document.createElement('button')
    row.className='row'
    row.dataset.id=c.id
    row.toggleAttribute('data-selected',chat===c)
    row.innerHTML=pic(c)+`<span class="labels"><span><strong>${text(c.name)}</strong>${c.muted?icon('mute'):''}<time>${c.time}</time></span>
      <span><small>${text(c.preview)}</small>${c.pinned?icon('pin'):''}${c.count?'<b>'+c.count+'</b>':''}</span></span>`
    let x,y
    row.onclick=()=>{if(!hold)openChat(c);hold=false}
    row.oncontextmenu=e=>{e.preventDefault();details(c)}
    row.onkeydown=e=>{
      hold=false
      if(e.key==='F10'&&e.shiftKey){e.preventDefault();details(c)}
    }
    row.onpointerdown=e=>{
      hold=false
      x=e.clientX;y=e.clientY
      if(e.button===0)holdTimer=setTimeout(()=>{hold=true;details(c)},550)
    }
    row.onpointermove=e=>{if(Math.abs(x-e.clientX)+Math.abs(y-e.clientY)>12)clearTimeout(holdTimer)}
    row.onpointerup=e=>{
      clearTimeout(holdTimer)
      if(!hold&&x-e.clientX>55&&Math.abs(y-e.clientY)<35){hold=true;pin(c)}
    }
    row.onpointercancel=()=>clearTimeout(holdTimer)
    rows.append(row)
  }
  if(!matches.length) rows.innerHTML='<p class="empty">Чатов не найдено</p>'
}
$('listScroll').onscroll=()=>document.querySelector('#list header').classList.toggle('compact',$('listScroll').scrollTop>42)
$('search').oninput=renderList
const atEnd=()=>feed.scrollHeight-feed.clientHeight-feed.scrollTop<35
const bottom=()=>{feed.scrollTop=feed.scrollHeight;$('jump').hidden=true}
$('jump').onclick=bottom
feed.onscroll=()=>$('jump').hidden=atEnd()
function renderMessages(){
  $('messages').replaceChildren()
  const day=label=>$('messages').insertAdjacentHTML('beforeend',`<span class="day">${label}</span>`)
  if(chat===anna)day('Вчера')
  if(!chat.messages.length)day('Напишите первое сообщение')
  chat.messages.forEach((m,index)=>{
    if(index===(chat===anna?historyLines.length:0))day('Сегодня')
    if(index===chat.boundary)$('messages').insertAdjacentHTML('beforeend','<div class="divider">Новые сообщения</div>')
    const row=document.createElement('div')
    row.className='msg'+(m.mine?' mine':'')
    const sent=m.mine&&!m.failed?`<span aria-label="Отправлено">${icon('check')}</span>`:''
    row.innerHTML=`<div class="bubble">${m.photo?'<button class="photo" aria-label="Открыть фотографию"><img alt="Озеро в горах" src="'+photos[0]+'"></button>':''}${m.file?icon('file')+'Маршрут.pdf'+(m.body?'\n':''):''}${text(m.body)}<time>${m.time}${sent}</time></div>`
    if(m.photo) {
      row.querySelector('button').onclick=photo
      const reaction=document.createElement('button')
      reaction.className='reaction'
      reaction.setAttribute('aria-label','Нравится')
      const like=()=>{
        reaction.innerHTML='<span>❤️ '+(m.heart?2:1)+'</span>'
        reaction.setAttribute('aria-pressed',!!m.heart)
      }
      reaction.onclick=()=>{m.heart=!m.heart;like()}
      like()
      row.append(reaction)
    }
    if(m.failed) {
      const retry=document.createElement('button')
      retry.className='failed'
      retry.textContent='Не отправлено · Повторить'
      retry.onclick=()=>{
        if(offline)return notify('Сначала подключитесь к сети')
        m.failed=false
        if(m===chat.messages.at(-1))chat.preview='Вы: '+(m.body||'Вложение')
        renderList()
        renderMessages();bottom()
      }
      row.append(retry)
    }
    $('messages').append(row)
  })
}
function remember() {
  if(chat){chat.draft=draft.value;chat.scroll=atEnd()?null:feed.scrollTop}
}
function openChat(c) {
  remember()
  chat=c
  $('thread').hidden=!c
  $('blank').hidden=!!c
  renderList()
  if(!c) return
  if(c.count){c.boundary=Math.max(0,c.messages.length-c.count);c.count=0;renderList()}
  $('title').innerHTML=pic(c)+`<span><strong>${text(c.name)}</strong><small>${text(c.detail)}</small></span>`
  $('title').onclick=$('info').onclick=()=>details(c)
  draft.value=c.draft
  $('composer').hidden=c.img===-1
  $('keyboard').hidden=!keyboard||c.img===-1
  renderMessages()
  renderFile()
  if(c.scroll==null)bottom()
  else feed.scrollTop=c.scroll
}
$('back').onclick=()=>{
  const id=chat.id
  openChat(null)
  rows.querySelector('[data-id="'+id+'"]')?.focus({preventScroll:true})
}
function input() {
  const stick=atEnd()
  draft.style.height='auto'
  draft.style.height=draft.scrollHeight+'px'
  const max=chat?.file?1024:4096
  const n=Array.from(draft.value).length
  $('counter').hidden=n<.9*max
  $('counter').textContent=n>max?'Уберите символов: '+(n-max):n+' / '+max
  $('send').disabled=(!draft.value.trim()&&!chat?.file)||!!(chat?.file&&chat.file.percent<100)||n>max
  if(stick)bottom()
}
draft.oninput=input
draft.onkeydown=e=>{
  if(e.key==='Enter'&&!e.shiftKey&&!e.isComposing){e.preventDefault();if(!$('send').disabled)send()}
}
function send(sticker) {
  if(chat.img===-1)return
  const body=sticker||draft.value.trim()
  const time=new Date().toLocaleTimeString('ru',{hour:'2-digit',minute:'2-digit'})
  chat.messages.push({body,time,mine:true,failed:offline,file:!sticker&&chat.file?.type==='file',photo:!sticker&&chat.file?.type==='photo'})
  chat.preview=(offline?'Не отправлено: ':'Вы: ')+(body||'Вложение')
  chat.order=Date.now();chat.time=time
  if(!sticker){draft.value='';chat.file=null}
  renderMessages();renderList();renderFile();bottom()
}
$('composer').onsubmit=e=>{e.preventDefault();if(!$('send').disabled)send()}
function renderFile(){
  const file=chat?.file, box=$('file')
  box.hidden=!file
  draft.placeholder=file?'Подпись':'Сообщение'
  if(file) {
    const n=file.percent
    box.innerHTML=icon(file.type)+`<div><b>${file.type==='file'?'Маршрут.pdf':'Озеро.jpg'}</b><small>${n===100?'Готово':offline?'Ожидание сети':n>=95?'Проверяем файл':'Загрузка · '+n+'%'}</small><progress max="100" value="${n}"></progress></div><button type="button" aria-label="Отменить загрузку">${icon('close')}</button>`
    box.querySelector('button').onclick=()=>{chat.file=null;renderFile()}
  }
  input()
}
function upload(type) {
  if(!chat||chat.img===-1)openChat(anna)
  const target=chat, file={type,percent:24}
  chat.file=file
  renderFile();bottom()
  const timer=setInterval(()=>{
    if(target.file!==file||file.percent>=100)return clearInterval(timer)
    if(offline)return
    file.percent=Math.min(100,file.percent+2)
    if(chat===target)renderFile()
  },240)
}
function photo() {
  const v=$('viewer')
  v.innerHTML=`<img src="${photos[0]}" alt="Озеро в горах"><button aria-label="Закрыть фотографию">${icon('close')}</button>`
  v.onclick=()=>v.close()
  v.showModal()
}
function menu(title,groups,top='') {
  sheet.innerHTML=`<header><h2 id="heading">${text(title)}</h2><button aria-label="Закрыть">${icon('close')}</button></header>${top}`
  sheet.querySelector('button').onclick=()=>sheet.close()
  for(const options of groups){
    const block=document.createElement('div')
    block.className='group'
    for(const [name,label,fn,checked] of options){
      const button=document.createElement('button')
      button.innerHTML=icon(name)+'<span>'+text(label)+'</span>'+(checked?icon('check'):'')
      if(typeof checked==='boolean')button.setAttribute('aria-pressed',checked)
      button.onclick=()=>{sheet.close();fn()}
      block.append(button)
    }
    sheet.append(block)
  }
  sheet.showModal()
  sheet.scrollTop=0
}
sheet.onclick=e=>{if(e.target===sheet&&e.clientY<sheet.getBoundingClientRect().top)sheet.close()}
function pin(c){ c.pinned=!c.pinned;renderList();notify(c.pinned?'Чат закреплён':'Чат откреплён') }
function details(c) {
  const note=pic(c)+'<h3>'+text(c.name)+'</h3><p>'+text(c.detail)+'</p>'
  menu('Сведения',[[['brand','Открыть чат',()=>openChat(c)],['pin',c.pinned?'Открепить':'Закрепить',()=>pin(c)],
    [c.muted?'bell':'mute',c.muted?'Включить уведомления':'Отключить уведомления',()=>{c.muted=!c.muted;renderList()}]]],note)
}
$('attach').onclick=()=>menu('Вложение',[[['photo','Озеро.jpg',()=>upload('photo')],['file','Маршрут.pdf',()=>upload('file')]]])
$('stickers').onclick=()=>menu('Стикеры',[['🌲','🏕️','☀️','💚'].map(s=>['smile',s,()=>send(s)])])
$('new').onclick=()=>menu('Новый чат',[[['group','Создать группу',()=>{
  menu('Новая группа',[[['check','Создать',()=>{
    const name=$('groupName').value.trim()
    if(!name)return notify('Укажите название группы')
    const c={id:chats.length,name,detail:'1 участник',img:-2,preview:'Группа создана',messages:[],draft:'',time:''}
    chats.unshift(c);openChat(c)
  }]]],'<input id="groupName" placeholder="Название группы" aria-label="Название группы" maxlength="60">')
}]],chats.filter(c=>c.detail.startsWith('@')).map(c=>['brand',c.name,()=>openChat(c)])])
function resizeText(){
  const stick=atEnd()
  const top=feed.getBoundingClientRect().top
  const first=[...document.querySelectorAll('.msg')].find(el=>el.getBoundingClientRect().bottom>top)
  const y=first?.getBoundingClientRect().top
  $('enlarge').setAttribute('aria-pressed',root.classList.toggle('large'))
  input()
  if(stick)bottom()
  else if(first)feed.scrollTop+=first.getBoundingClientRect().top-y
}
$('enlarge').onclick=resizeText
function network(){
  if(!chat)openChat(anna)
  const stick=atEnd()
  offline=!offline
  $('offline').hidden=!offline
  $('offline').innerHTML=offline?'Нет сети <button>Подключиться</button>':''
  if(offline)$('offline').querySelector('button').onclick=network
  $('states').style.color=offline?'var(--error)':''
  renderFile()
  if(stick)bottom()
}
function toggleKeyboard() {
  if(!chat||chat.img===-1)openChat(anna)
  keyboard=!keyboard
  $('keyboard').hidden=!keyboard
  bottom()
}
for(const letters of ['йцукенгшщзхъ','фывапролджэ','ячсмитьбю',['Удалить','Пробел','Ввод']]){
  const row=document.createElement('div')
  for(const letter of letters){
    const b=document.createElement('button')
    b.textContent=letter
    if(letter.length>1)b.className='space'
    b.onclick=()=>{
      if(letter==='Удалить')draft.value=Array.from(draft.value).slice(0,-1).join('')
      else draft.value+=letter==='Пробел'?' ':letter==='Ввод'?'\n':letter
      input()
    }
    row.append(b)
  }
  $('keyboard').append(row)
}
const appearance=()=>Object.entries(themes).map(([key,title])=>[key,title,()=>theme(key),root.dataset.theme===key])
const sizeOption=()=>['text','Крупный текст',resizeText,root.classList.contains('large')]
function visualOption(key,label){
  return ['sliders',label,()=>{
    const stick=atEnd()
    root.classList.toggle(key)
    if(stick)bottom()
  },root.classList.contains(key)]
}
$('settings').onclick=()=>menu('Настройки',[appearance(),[sizeOption(),['shield','Безопасность',()=>openChat(chats.find(c=>c.img===-1))]]],
  pic({img:8})+'<h3>София Морозова</h3><p>@sofia</p>')
$('states').onclick=()=>menu('Состояния макета',[
  [['net',offline?'Подключиться':'Нет сети',network,offline],['file','Загрузка файла',()=>upload('file')],
    ['old','Чтение выше конца ленты',()=>{openChat(anna);feed.scrollTop=130}],
    ['key','Клавиатура',toggleKeyboard,keyboard],['photo','Просмотр фото',photo]],
  [sizeOption(),...appearance()],
  [visualOption('glass','Полупрозрачное поле ввода'),visualOption('contrast','Повышенный контраст'),
    visualOption('still','Уменьшение движения')]
],'<p>Тестовая переписка. Сообщения и файлы остаются в этом окне.</p>')
window.onkeydown=e=>{
  if(e.key==='Escape'&&!sheet.open&&!$('viewer').open&&chat)$('back').click()
}
openChat(desktop.matches?anna:null)
