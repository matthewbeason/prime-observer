/* Renderer only. The Python projection owns windows, forecasts and operational semantics. */
(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const synthetic = new URLSearchParams(location.search).get('synthetic') === '1';
  const number = (v, digits = 1) => Number.isFinite(v) ? v.toLocaleString(undefined, { maximumFractionDigits: digits }) : '—';
  const money = (v, digits = 2) => Number.isFinite(v) ? `${v < 0 ? '−' : ''}$${Math.abs(v).toFixed(digits)}` : '—';
  const percent = v => Number.isFinite(v) ? `${number(v)}%` : '—';
  const coverage = v => Number.isFinite(v) ? percent(v * 100) : '—';
  const statusNames = { ok:'Fresh', partial:'Partial', unavailable:'Unavailable', stale:'Stale', not_configured:'Not configured', active:'Active', recovered:'Recovered', suppressed:'Suppressed', pending:'Confirming', action:'Action required', watch:'Watch', healthy:'Healthy', insufficient:'Insufficient data', action_required:'Action required', insufficient_data:'Insufficient data' };
  const tones = { ok:'ok', healthy:'ok', recovered:'ok', watch:'watch', pending:'watch', suppressed:'watch', partial:'watch', stale:'watch', unavailable:'risk', action:'risk', action_required:'risk', active:'risk', insufficient:'watch', insufficient_data:'watch' };
  const el = (tag, text, className) => { const item = document.createElement(tag); if(text !== undefined) item.textContent = text; if(className) item.className = className; return item; };
  const pill = (status, text) => el('span', text || statusNames[status] || status, `pill ${tones[status] || ''}`);
  const formatTime = (value, options = {}) => value ? new Intl.DateTimeFormat('en-US', { timeZone:$('zoneSelect').value, month:'short', day:'numeric', hour:'numeric', minute:'2-digit', ...options }).format(new Date(value)) : '—';
  const utcDay = value => value ? new Intl.DateTimeFormat('en-US',{timeZone:'UTC',month:'short',day:'numeric'}).format(new Date(value)) : '—';
  const timeRange = w => w ? `${formatTime(w.start)} – ${formatTime(w.end)}` : '—';
  const localZone = () => $('zoneSelect').value === 'UTC' ? 'UTC' : 'Phoenix';
  const chartColors = ['var(--accent)', 'var(--risk)', 'var(--ok)', 'var(--watch)', 'var(--chart-mesh)'];
  const chartSelections = new Map();
  const openGroups = new Map();
  let artifact, lastPayload, accountId, appId, observer;
  let contextKey = '';
  let refreshing = false;
  let restoreChartFocus = null;
  $('modeLink').href = synthetic ? './cloud-services.html' : './cloud-services.html?synthetic=1';
  $('modeLink').textContent = synthetic ? 'Production' : 'Synthetic preview';
  $('cloudStatus').classList.toggle('synthetic', synthetic);
  if(synthetic) $('cloudStatus').textContent = 'SYNTHETIC DATA · Loading preview';

  function metric(label, value, note, state = '') {
    const box = el('div', undefined, `metric ${state}`);
    box.append(el('div', label, 'label'), el('div', value, 'value'), el('div', note, 'note'));
    return box;
  }
  function table(title, pairs) {
    const table = el('table'); table.append(el('caption', title));
    const tbody = el('tbody');
    for(const [name,value] of pairs) { const tr = el('tr'); const th = el('th', name); th.scope='row'; tr.append(th,el('td', String(value ?? '—'))); tbody.append(tr); }
    table.append(tbody); return table;
  }
  function selected() {
    const account = artifact.accounts.find(a => a.id === accountId) || artifact.accounts[0];
    const app = account?.applications.find(a => a.id === appId) || account?.applications.find(a => a.id === account.priority_application_id) || account?.applications[0];
    return [account,app];
  }
  function context() {
    const [account,app] = selected(); if(!account) return;
    accountId = account.id; appId = app?.id;
    $('accountSelect').replaceChildren(...artifact.accounts.map(a => new Option(a.name,a.id)));
    $('accountSelect').value = accountId;
    $('appSelect').replaceChildren(...account.applications.map(a => new Option(account.applications.length>1?`${a.name} · ${statusNames[a.operational.verdict]}`:a.name,a.id)));
    $('appSelect').value = appId || '';
    $('appSelect').disabled = !app;
    render();
  }
  function rememberOpen() {
    if(!contextKey) return;
    openGroups.set(contextKey, [...$('charts').querySelectorAll('details[open]')].map(d=>d.dataset.group));
  }

  function executive(account,app) {
    const op=app?.operational || account.operational, c=account.capacity, f=account.financial, eff=app?.effective_capacity;
    const dom=$('executive'); dom.dataset.verdict = op.verdict;
    $('verdictHeading').textContent = statusNames[op.verdict].toUpperCase();
    $('operationalScope').textContent = app?.name || account.name;
    $('priorityHeading').textContent = op.priority;
    $('prioritySummary').textContent = `${op.summary}${op.demand_explanation?` ${op.demand_explanation}`:''}`;
    $('recommendation').textContent = `Next: ${op.recommendation}`;
    $('dimensions').replaceChildren(pill(op.dimensions.collection,`Data · ${statusNames[op.dimensions.collection]}`),
      pill(op.dimensions.application,`App · ${statusNames[op.dimensions.application]}`),
      pill(op.dimensions.capacity_finance,`Exposure · ${statusNames[op.dimensions.capacity_finance]}`));
    const cost = f.estimated_current_usd, known=f.expenditure_lower_bound_usd;
    const finance=$('executiveFinance');
    const budgetNote=f.budget_exceeded ? 'Operating budget exceeded' : Number.isFinite(f.remaining_budget_usd) ? `${money(f.remaining_budget_usd)} remaining` : 'Budget headroom uncertain';
    finance.replaceChildren(el('div','Account expenditure · current billing period','small'),
      el('div',`${Number.isFinite(cost)?money(cost):Number.isFinite(known)?'≥ '+money(known):'—'} / ${money(f.budget_usd)}`,`finance-big ${f.budget_exceeded?'risk':''}`),
      el('p',`${budgetNote}${f.historical_breach_date ? ` · crossed ${formatTime(f.historical_breach_date,{hour:undefined,minute:undefined})}` : ''}`,'finance-note'),
      el('p',`${Number.isFinite(f.projected_usd)?`${money(f.projected_usd)} projected · ${f.headline_basis==='verified_recovery'?'verified recovery trajectory':'current trajectory'}`:'Projection unavailable'} · ${f.confidence} forecast confidence · ${coverage(f.coverage)} usage coverage${f.missing_hours?` · ${f.missing_hours} missing hours`:''}${f.includes_other_usage?'':' · other charges incomplete'}`,'small'));
    $('capacityCards').replaceChildren(
      metric(`${utcDay(c.day_start)} UTC allocation day · account`,number(c.neurons ?? c.consumption_lower_bound,0),`${number(c.allocation,0)} included · ${coverage(c.coverage)} coverage${app?` · app ${number(app.allocation_day.neurons,0)}`:''}`,c.exhaustion_state==='reached'?'risk':''),
      metric('Included headroom',`${number(c.remaining,0)} neurons`,`${number(eff?.remaining_included_scans,0)} estimated scans · ${c.exhaustion_state==='projected'?`exhaustion ${number(c.exhaustion_hours)}h`:c.allocation_effect==='service_limit'?'free-tier service limit':'paid overage threshold'}`),
      metric('Efficiency · rolling 24h',`${number(eff?.current_neurons_per_scan)} n/scan`,`${number(eff?.baseline_neurons_per_scan)} reference · ${app?.baseline.verification_state?.replaceAll('_',' ')||op.baseline_confidence}`),
      metric('Served / attempted · rolling 24h',`${number(app?.demand.served,0)} / ${number(app?.demand.attempted,0)}`,`${number(app?.demand.failed,0)} failed · ${number(app?.demand.rate_limited,0)} rate-limited${app?.demand.censored?' · censored demand':''}`));
  }

  function signalValue(e,key,value) {
    if(!Number.isFinite(value))return '—';
    if(key==='budget_risk')return money(value);
    if(['database_hit_drop','error_rate','allocation_near'].includes(key))return percent(value);
    if(key==='guest_consumption')return `${number(value)} pp`;
    if(key==='latency')return `${number(value)} ms`;
    return number(value,3);
  }
  function incidentNode(incident) {
    const detail=el('details',undefined,'incident'); detail.dataset.severity=incident.severity; detail.id=`incident-${incident.id}-${incident.scope.replace(/[^a-zA-Z0-9]/g,'-')}`;
    const summary=el('summary'); const content=el('div'); content.append(el('div',`${incident.title} · ${incident.scope}`,'incident-title'),el('p',incident.summary,'incident-summary'));
    summary.append(content,pill(incident.state==='active'||incident.state==='suppressed'?incident.severity:incident.state,incident.verification_impaired?`${statusNames[incident.severity]} · evidence impaired`:undefined)); detail.append(summary);
    const body=el('div',undefined,'incident-body');
    body.append(el('p',`Detected ${formatTime(incident.first_detected)} · incident open ${number(incident.duration_hours)} h · last observed ${formatTime(incident.last_observed)}`),
      el('p',`Estimated first supported abnormal hour ${formatTime(incident.estimated_onset)} · ${statusNames[incident.state]}`),el('p',incident.consequence),el('p',`Investigation: ${incident.recommendation}`));
    for(const a of incident.signals) {
      const e=a.evidence || {}, confirmed=a.last_confirmed_evidence, row=el('div',undefined,'signal');
      row.append(pill(a.presentation==='superseded'?'recovered':a.status,a.presentation==='superseded'?'Superseded by observed exhaustion':undefined),el('p',a.message),el('p',`Observed ${signalValue(e,a.id,e.value)} · reference ${signalValue(e,a.id,e.baseline)} · entry ${signalValue(e,a.id,e.entry_threshold)} · recovery ${signalValue(e,a.id,e.recovery_threshold)}`),
        el('p',`Window ${formatTime(e.window_start)} – ${formatTime(e.window_end)} · ${a.clear_count || 0} recovery observations${a.recovered_at?` · recovered ${formatTime(a.recovered_at)}`:''}${a.suppression_reason?` · ${a.suppression_reason}`:''}`,'small'));
      if(e.activity) row.append(el('p',`Observed abnormal hours: ${e.activity.abnormal_hours}/${e.activity.covered_hours} covered in last 24h · last six hours: ${e.activity.recent_clear_hours} clear · recovery evaluations span ${number(a.recovery_verification_hours||0)} h`,'small'));
      if(a.status==='suppressed' && confirmed) row.append(el('p',`Last confirmed ${formatTime(confirmed.window_end)} · observed ${signalValue(confirmed,a.id,confirmed.value)} (historical evidence)`,'small'));
      body.append(row);
    }
    detail.append(body); return detail;
  }
  function renderIncidents(account,app) {
    const items=app?.incidents || account.incidents || [], prior=new Set([...$('incidents').querySelectorAll('details[open]')].map(d=>d.id));
    const active=items.filter(i=>i.state!=='recovered'); const recovered=items.filter(i=>i.state==='recovered');
    $('incidentCount').textContent=`${active.length} current${recovered.length?` · ${recovered.length} recovered`:''}`;
    const nodes=active.map(incidentNode);
    if(!active.length) nodes.push(el('p','No current incidents in the evaluated windows.','small'));
    if(recovered.length){const d=el('details',undefined,'group');d.id='recovered-incidents';d.append(el('summary',`${recovered.length} recovered incidents`));const inner=el('div',undefined,'incident-body');inner.append(...recovered.map(incidentNode));d.append(inner);nodes.push(d);}
    $('incidents').replaceChildren(...nodes);
    $('incidents').querySelectorAll('details').forEach(d=>{d.open=prior.has(d.id);});
  }

  function chart(id,title,rows,series,{format=number,unit='',percentAxis=false,minimumMax=0,symlog=0,breakReset=false,breach=null,wide=false,timeMode=null,readoutFields=[]}={}) {
    const box=el('article',undefined,`chart${wide?' wide':''}`);box.append(el('h3',title));
    const data=rows.map(r=>({...r,time:new Date(r.start)})).sort((a,b)=>a.time-b.time);
    const values=data.flatMap(r=>series.map(s=>r[s.key])).filter(Number.isFinite);
    if(!values.length){box.append(el('p','Insufficient covered observations.','empty small'));return box;}
    const legend=el('div',undefined,'legend');series.forEach((s,index)=>{const label=el('span'); const swatch=el('i',undefined,`swatch ${s.dashed?'dashed':''}`);swatch.style.setProperty('--series-color',s.color || chartColors[index%chartColors.length]);label.append(swatch,document.createTextNode(s.label));legend.append(label);});box.append(legend);
    if(symlog) box.append(el('p','Compressed logarithmic scale · absolute values available by selecting an interval.','small'));
    const plot=el('div',undefined,'plot');box.append(plot);const readout=el('output','Select an interval for values.');readout.setAttribute('aria-live','polite');box.append(readout);
    const selectionKey=`${contextKey}:${$('rangeSelect').value}:${id}`;
    let selectedIndex=data.findIndex(d=>d.start===chartSelections.get(selectionKey));
    const draw=()=>{
      const width=Math.floor(plot.getBoundingClientRect().width);if(width<100)return;
      const height=190,left=52,right=34,top=12,bottom=36;
      const wasFocused = plot.contains(document.activeElement);
      plot.replaceChildren();
      const extent=d3.extent(data,d=>d.time);if(+extent[0]===+extent[1])extent[1]=new Date(+extent[0]+3600000);
      const x=d3.scaleUtc().domain(extent).range([left,width-right]);
      const y=(symlog?d3.scaleSymlog().constant(symlog):d3.scaleLinear()).domain([0,percentAxis?100:Math.max(.001,minimumMax,d3.max(values))]).nice().range([height-bottom,top]);
      const svg=d3.select(plot).append('svg').attr('viewBox',`0 0 ${width} ${height}`).attr('width',width).attr('height',height).attr('role','img').attr('aria-label',title+' · '+unit).attr('tabindex',0).attr('data-chart-id',id);
      const compact=v=>format===money?`$${number(v, v<1?2:0)}`:format===percent?`${number(v,0)}%`:new Intl.NumberFormat('en-US',{notation:'compact',maximumFractionDigits:1}).format(v);
      const yAxis=d3.axisLeft(y).ticks(4).tickFormat(compact);
      if(symlog){const ticks=[0,symlog];for(let v=symlog*10;v<=y.domain()[1];v*=10)ticks.push(v);yAxis.tickValues(ticks);}
      svg.append('g').attr('transform',`translate(${left},0)`).call(yAxis);
      const daily=(timeMode || ($('rangeSelect').value==='24'?'hour':'day'))==='day';
      const tickFormat=v=>daily?utcDay(v):formatTime(v,{month:undefined,day:undefined,hour:'numeric',minute:undefined});
      svg.append('g').attr('transform',`translate(0,${height-bottom})`).call(d3.axisBottom(x).ticks(width<450?3:5).tickFormat(tickFormat));
      if(breach && new Date(breach)>=extent[0] && new Date(breach)<=extent[1]) svg.append('line').attr('x1',x(new Date(breach))).attr('x2',x(new Date(breach))).attr('y1',top).attr('y2',height-bottom).style('stroke','var(--risk)').attr('stroke-dasharray','2 4');
      for(const [index,s] of series.entries()){
        const color=s.color || chartColors[index%chartColors.length];
        const lineData=[];
        data.forEach((r,i)=>{if(breakReset && i>0 && r.reset_boundary && !s.reference)lineData.push({});lineData.push(r);});
        const line=d3.line().defined(r=>Number.isFinite(r[s.key]) && (s.reference || s.forecast || !r.partial || s.joinPartial)).x(r=>x(r.time)).y(r=>y(r[s.key]));
        svg.append('path').datum(lineData).attr('d',line).attr('fill','none').style('stroke',color).attr('stroke-width',s.reference?2.2:2).attr('stroke-dasharray',s.dashed?'6 4':null);
        if(!s.reference && !s.forecast)svg.append('g').selectAll('circle').data(data.filter(r=>Number.isFinite(r[s.key]))).join('circle').attr('cx',r=>x(r.time)).attr('cy',r=>y(r[s.key])).attr('r',r=>r.partial?4:2.4).style('fill',r=>r.partial?'var(--chart)':color).style('stroke',color).attr('stroke-width',r=>r.partial?2:0);
      }
      const cursor=svg.append('line').attr('y1',top).attr('y2',height-bottom).style('stroke','var(--chart-crosshair)').style('visibility','hidden');
      function choose(i){selectedIndex=Math.max(0,Math.min(data.length-1,i));const row=data[selectedIndex];chartSelections.set(selectionKey,row.start);cursor.attr('x1',x(row.time)).attr('x2',x(row.time)).style('visibility','visible');readout.textContent=`${daily?`${utcDay(row.allocation_day||row.start)} UTC · `:''}${formatTime(row.start)}${row.end?` – ${formatTime(row.end)}`:''}${row.partial?' · partial period':''}${row.forecast?' · projected':''} · ${series.map(s=>`${s.label} ${format(row[s.key])}`).concat(readoutFields.map(s=>`${s.label} ${number(row[s.key],0)}`)).join(' · ')}`;}
      if(selectedIndex>=0)choose(selectedIndex);
      if(wasFocused||restoreChartFocus===id){svg.node().focus({preventScroll:true});restoreChartFocus=null;}
      const locate=event=>choose(d3.bisector(r=>r.time).center(data,x.invert(d3.pointer(event)[0])));
      svg.on('pointermove',event=>{if(event.pointerType==='mouse')locate(event);}).on('click',locate).on('keydown',event=>{if(!['ArrowLeft','ArrowRight','Home','End'].includes(event.key))return;event.preventDefault();choose(event.key==='Home'?0:event.key==='End'?data.length-1:(selectedIndex<0?data.length-1:selectedIndex)+(event.key==='ArrowLeft'?-1:1));});
    };
    observer.observe(plot);requestAnimationFrame(draw);plot._draw=draw;
    return box;
  }
  function makeGroup(key,title,subtitle,build,open) {
    const d=el('details',undefined,'group');d.dataset.group=key;d.id=`chart-group-${key}`;const summary=el('summary');summary.append(el('span',title),el('span',subtitle,'small'));d.append(summary);const body=el('div',undefined,'group-body');d.append(body);
    const load=()=>{if(d.open&&!body.childElementCount){body.append(...build());for(const plot of body.querySelectorAll('.plot'))requestAnimationFrame(()=>plot._draw());}};
    d.addEventListener('toggle',()=>{load();rememberOpen();});d.open=open;requestAnimationFrame(load);return d;
  }
  function coverageEvidence(rows,app) {
    const box=el('div',undefined,'wide');
    for(const [key,label] of [['provider_coverage_pct','Worker analytics'],['application_coverage_pct','Application telemetry']]){
      box.append(el('p',`${label} · ${coverage(app?.current[key==='provider_coverage_pct'?'provider_coverage':'application_coverage'])} rolling 24h`,'small'));
      const strip=el('div',undefined,'coverage-strip');strip.style.setProperty('--buckets',Math.max(1,rows.length));strip.setAttribute('role','img');strip.setAttribute('aria-label',`${label} covered intervals`);
      rows.forEach(r=>{const value=r[key];const span=el('span',undefined,value===100?'full':value>0?'partial':'missing');if(r.partial)span.classList.add('partial-period');span.title=`${formatTime(r.start)} · ${percent(value)} coverage${r.partial?' · partial allocation day':''}`;strip.append(span);});box.append(strip);
    }
    const missing=rows.filter(r=>r.provider_coverage_pct!==100 || r.application_coverage_pct!==100);
    box.append(el('p','Green: covered · amber: partial · outlined: missing. Partial allocation days are marked independently.','small'));
    if(missing.length)box.append(table('Incomplete intervals',missing.map(r=>[formatTime(r.start),`Worker ${percent(r.provider_coverage_pct)} · application ${percent(r.application_coverage_pct)}`])));
    return [box];
  }
  function renderCharts(account,app) {
    observer?.disconnect();observer=new ResizeObserver(entries=>entries.forEach(e=>e.target._draw?.()));
    const range=Number($('rangeSelect').value), hourly=range===24;
    const select=h=>hourly?h.hourly:h.daily.slice(-range);
    const rows=app?select(app.history):[];const accountRows=select(account.history);
    const byTime=new Map(rows.map(r=>[r.start,r]));
    const sole=app?.account_usage_relationship==='sole_application';
    const paired=accountRows.map(r=>({...r,app_neurons:byTime.get(r.start)?.[hourly?'daily_neurons_to_date':'neurons'],app_velocity:byTime.get(r.start)?.velocity_per_hour,reset_boundary:hourly&&r.reset_boundary}));
    const f=account.financial;
    const financial=new Map();
    const point=t=>{if(!financial.has(t))financial.set(t,{start:t,budget:f.budget_usd});return financial.get(t);};
    (f.history||[]).forEach(r=>Object.assign(point(r.end),{allocation_day:r.start,cost:r.cumulative_cost_usd,lower_bound:r.cumulative_cost_usd==null?r.lower_bound_usd:null,partial:r.partial}));
    for(const scenario of f.scenarios||[])for(const p of scenario.points||[])Object.assign(point(p.start),{[scenario.id]:p.value,forecast:p.start!==f.observed_through});
    const financialRows=[...financial.values()];
    const s=(key,label,extra={})=>({key,label,...extra});
    const ref=(key,label,color='var(--watch)')=>s(key,label,{reference:true,dashed:true,color});
    const charts=[
      ['capacity','AI consumption and allocation',sole?'Account includes sole app':'Shared account allowance',()=>[
        chart('allocation',hourly?'Cumulative since reset · hourly':'Consumption per allocation day',paired,[s(hourly?'daily_neurons_to_date':'neurons','Account usage'),ref('allocation','Included allowance','var(--risk)'),...(sole?[]:[s('app_neurons','Selected app',{color:'var(--ok)'})])],{symlog:paired.some(r=>(hourly?r.daily_neurons_to_date:r.neurons)>8*account.capacity.allocation)?account.capacity.allocation:0,breakReset:hourly,wide:true,unit:'neurons'}),
        ...(hourly?[chart('velocity','Hourly consumption velocity',paired,[s('velocity_per_hour','Account'),...(sole?[]:[s('app_velocity','Selected app',{color:'var(--ok)'})])],{wide:true,unit:'neurons/hour'})]:[])]],
      ['reliability','Request reliability','Error rate and invocation volume',()=>[
        chart('errors','Invocation error rate',rows,[s('error_rate_pct','Errors',{color:'var(--risk)'})],{format:percent,minimumMax:5,unit:'percent'}),chart('requests','Worker invocations',rows,[s('requests','Invocations')],{unit:'count'})]],
      ['efficiency','Application efficiency','Database and unit resource use',()=>[
        chart('db','Database hit ratio',rows,[s('database_hit_pct','Observed'),ref('baseline_database_hit_pct','Historical reference')],{format:percent,percentAxis:true,unit:'percent'}),
        chart('unit','Neurons per successful scan',rows,[s('neurons_per_scan','Observed'),ref('baseline_neurons_per_scan','Historical reference')],{unit:'neurons/scan'})]],
      ['guest','Guest versus authenticated demand','Scan and neuron shares',()=>[
        chart('cohort-scans','Scan share by cohort',rows,[s('guest_demand_pct','Guest'),s('authenticated_demand_pct','Authenticated',{color:'var(--ok)'})],{format:percent,percentAxis:true,unit:'percent',readoutFields:[s('guest_scans','Guest attempts'),s('authenticated_scans','Authenticated attempts')]}),
        chart('cohort-neurons','Neuron share by cohort',rows,[s('guest_neuron_pct','Guest'),s('authenticated_neuron_pct','Authenticated',{color:'var(--ok)'})],{format:percent,percentAxis:true,unit:'percent',readoutFields:[s('guest_neurons','Guest neurons'),s('authenticated_neurons','Authenticated neurons')]}),
        chart('cohort-efficiency','Neurons per attempted scan by cohort',rows,[s('guest_neurons_per_attempt','Guest'),s('authenticated_neurons_per_attempt','Authenticated',{color:'var(--ok)'})],{unit:'neurons/attempt'})]],
      ['finance','Financial trajectory','Billing-period costs and forecasts',()=>[
        chart('billing','Estimated period expenditure',financialRows,[s('cost','Observed estimate',{joinPartial:true}),...(financialRows.some(r=>Number.isFinite(r.lower_bound))?[s('lower_bound','Observed lower bound',{dashed:true,color:'var(--watch)'})]:[]),ref('budget','Advisory budget','var(--risk)'),s('healthy','Return to healthy',{forecast:true,dashed:true,color:'var(--ok)'}),s('trajectory','Current trajectory',{forecast:true,dashed:true,color:'var(--accent)'}),s('elevated','Sustained elevated',{forecast:true,dashed:true,color:'var(--chart-mesh)'})],{format:money,unit:'USD',wide:true,breach:f.historical_breach_date,timeMode:'day'}),
        chart('daily-cost','Daily estimated AI overage',f.history||[],[s('daily_ai_cost_usd','AI overage')],{format:money,unit:'USD',wide:true,timeMode:'day'}),
        el('p',f.historical_breach_date?`Vertical marker shows the first covered billing observation at the budget threshold · ${formatTime(f.historical_breach_date)} ${localZone()}.`:'No independently established historical budget crossing shown.','small wide'),
        table('Conditional forecast scenarios', (f.scenarios||[]).map(s=>[s.label,`${Number.isFinite(s.conditional_projected_usd)?`${money(s.conditional_projected_usd)} conditional from floor; unknown past charges excluded`:money(s.projected_usd)} · ${s.breach_date?`estimated breach during ${utcDay(s.breach_date)} UTC allocation day starting ${formatTime(s.breach_date)} ${localZone()}`:f.budget_exceeded?'already over budget':Number.isFinite(s.projected_usd)?'no breach projected':'insufficient evidence'}`]))]],
      ['data_quality','Collection quality','Coverage timeline and gaps',()=>coverageEvidence(rows,app)]
    ];
    const priority=app?.operational.priority_group||account.operational.priority_group;
    const order=priority?charts.findIndex(c=>c[0]===priority):-1;if(order>0)charts.unshift(charts.splice(order,1)[0]);
    const open=openGroups.get(contextKey)??(priority?[priority]:[]);
    $('charts').replaceChildren(...charts.map(([key,title,subtitle,build])=>makeGroup(key,title,subtitle,build,open.includes(key))));
  }
  function details(account,app) {
    const f=account.financial,c=account.capacity,b=app?.baseline,e=app?.effective_capacity,d=app?.decomposition;
    const sections=[];
    const add=(title,rows)=>sections.push(table(title,rows));
    add('Measurement windows', [['Account and app allocation day',`${utcDay(account.today.start)} UTC · ${timeRange(account.today)} ${localZone()}`],['Comparable rolling 24 hours',timeRange(account.current)],['Previous comparable interval',timeRange(account.previous)],['Billing period',`${utcDay(f.period_start)} UTC – ${utcDay(f.period_end)} UTC · observed through ${formatTime(f.observed_through)}`],['Historical reference',`${formatTime(b?.start)} – ${formatTime(b?.end)} · ${b?.season||'—'}`],['Next allocation reset',`${formatTime(c.reset_at)} (${c.reset_at?.slice(11,16)} UTC)`],['Allocation prediction',`${c.forecast_method} · ${c.profile_days} days · ${c.confidence} confidence`]]);
    add('Account allocation capacity', [['Observed neurons',number(c.neurons,0)],['Observed neuron lower bound',number(c.consumption_lower_bound,0)],['Included allowance',number(c.allocation,0)],['Included headroom',number(c.remaining,0)],['Consumption velocity',`${number(c.velocity_per_hour)} neurons/hour`],['Projected allocation day demand',number(c.projected_daily_neurons,0)],['Exhaustion',`${c.exhaustion_state.replaceAll('_',' ')} · ${number(c.exhaustion_hours)} h`],['Time to reset',`${number(c.reset_hours)} h`],['Elapsed-hour coverage',coverage(c.coverage)],['Forecast method',`${c.forecast_method} · ${c.profile_days} days · ${c.confidence} confidence`]]);
    add('Application effective capacity · rolling 24h efficiency', [['Included scans at current efficiency',number(e?.included_scans,0)],['Remaining included scans',number(e?.remaining_included_scans,0)],['Included scans at healthy efficiency',number(e?.healthy_included_scans,0)],['Estimated capacity lost',number(e?.capacity_lost_scans,0)],['Sustainable scans/day within budget',number(e?.sustainable_scans_per_day,0)],['Marginal AI cost/scan after allowance',money(e?.marginal_ai_cost_per_scan_usd,4)],['Blended account cost/scan (sole app)',money(e?.blended_cost_per_scan_usd,4)],['Attributed AI overage/scan',money(e?.attributed_ai_cost_per_scan_usd,4)],['Assumptions',e?.assumptions]]);
    add('Demand decomposition · rolling 24h vs healthy reference', [['Observed neuron change',number(d?.change_neurons,0)],['Served-volume effect',number(d?.volume_effect,0)],['Unit-efficiency effect',number(d?.efficiency_effect,0)],['Unattributed residual',number(d?.unattributed_effect,3)],['Reference scans → observed',`${number(d?.baseline_scans,0)} → ${number(d?.observed_scans,0)}`],['Reference unit use → observed',`${number(d?.baseline_neurons_per_scan)} → ${number(d?.observed_neurons_per_scan)}`],['Method',d?.method||d?.reason],['Interpretation',d?.interpretation],['Demand limitation',app?.demand.limitation],['Association',app?.hypotheses.join(' ')||'No supported association']]);
    add('Contributing observations · rolling 24h vs healthy reference',Object.entries(d?.drivers||{}).map(([key,v])=>[key.replaceAll('_',' '),`${number(v.observed)} observed · ${number(v.reference)} healthy · ${number(v.difference)} difference`]).concat([['Interpretation','Correlations and measured differences; inference attempts may include retries, and a separate retry count is unavailable.']]));
    add('Billing attribution · account shared', [['Subscription',money(f.base_usd)],['AI overage',money(f.estimated_ai_overage_usd)],['Observed expenditure lower bound',money(f.expenditure_lower_bound_usd)],['Actual reported usage charges',money(f.reported_usage_usd)],['Attributed AI overage',money(f.attribution.attributed_ai_overage_usd)],['Unattributed AI overage',money(f.attribution.unattributed_ai_overage_usd)],['Unattributed expenditure including shared costs',money(f.attribution.unattributed_expenditure_usd)],['Attribution coverage (covered account neurons)',coverage(f.attribution.coverage)],['App attributed overage',money(app?.financial.attributed_ai_overage_usd)],['App matched billing hours',coverage(app?.financial.coverage)],['Attribution method',f.attribution.method],['Uncertainty',f.attribution.uncertainty]]);
    const ev=f.forecast_evidence||{}; add('Forecast evidence', [['Headline',f.headline_scenario?f.headline_basis.replaceAll('_',' '):'Unavailable'],['Missing account hours',number(f.missing_hours,0)],['Coverage method',f.estimation_method],['Complete recent days',`${ev.recent_complete_days}/7`],['Historical complete days',`${ev.historical_complete_days}/30`],['Healthy days',number(ev.healthy_days)],['Relative variability',coverage(ev.relative_variability)],['Recent change',percent(ev.recent_shift_pct)],['Current rolling day change',percent(ev.current_shift_pct)],['Seasonal groups',ev.seasonal_support?'Supported':'Pooled fallback'],['Forecast horizon',`${number(ev.horizon_days,0)} days`],['Walk-forward daily overage MAE',`${money(ev.backtest_daily_overage_mae_usd)} (${number(ev.backtest_days,0)} held-out days)`],['Limitations',f.forecast_limitations],...f.scenarios.map(s=>[s.label,`${number(s.daily_neurons,0)} reference daily neurons · ${s.reason}`])]);
    add('Healthy operational baseline · matched rolling 24h',Object.entries(b?.metrics||{}).map(([key,v])=>[key.replaceAll('_',' '),`${number(v.median)} median · ${number(v.mad)} MAD · ${v.samples} samples`]).concat([['Verification state',b?.verification_state?.replaceAll('_',' ')],['Established',formatTime(b?.established_at)],['Verified',formatTime(b?.verified_at)],['Statistical confidence',b?.statistical_confidence],['Reason',b?.verification_reason],['Sample depth',`${b?.covered_count}/30 covered · ${b?.missing_samples} more minimum samples`],['Reference held from',formatTime(b?.frozen_at)],['Selection',b?.method]]));
    const provenance=k=>artifact.provenance?.provider_native.includes(k)?'provider':artifact.provenance?.application_reported.includes(k)?'application':'calculated';
    const numeric=Object.entries(app?.current||{}).filter(([,v])=>typeof v==='number');
    add('Application metrics · rolling 24h',numeric.map(([k,v])=>[`${k.replaceAll('_',' ')} (${provenance(k)})`,number(v,3)]));
    add('Application rolling 24h vs previous comparable 24h',Object.entries(app?.previous_comparison.metrics||{}).map(([k,v])=>[k.replaceAll('_',' '),`${number(v.current)} current · ${number(v.previous)} previous · ${percent(v.change_pct)} change`]));
    add('Application metrics · latest closed hour',Object.entries(app?.latest_hour||{}).filter(([,v])=>typeof v==='number').map(([k,v])=>[`${k.replaceAll('_',' ')} (${provenance(k)})`,number(v,3)]));
    add('Collection and provenance',[['Account usage',`${statusNames[account.usage_source.status]} · ${formatTime(account.usage_source.last_success)}`],['Worker analytics',`${statusNames[app?.sources.provider_native.status]} · ${formatTime(app?.sources.provider_native.last_success)}`],['App telemetry',`${statusNames[app?.sources.application_reported.status]} · ${formatTime(app?.sources.application_reported.last_success)}`],['Neuron basis',`${account.neuron_basis} account · ${app?.neuron_basis||'—'} app`],['Artifact generated',formatTime(artifact.generated_at)],['Display zone',localZone()],['Reset basis','UTC; billing and allocation calculations use UTC']]);
    add('Completed-day historical metrics · empirical distribution',Object.entries(app?.trends.baselines['7']||{}).map(([k,v])=>[k.replaceAll('_',' '),`${number(v.median)} median / ${number(v.mean)} mean (${v.days}/7) · ${number(app.trends.baselines['30'][k].median)} median / ${number(app.trends.baselines['30'][k].mean)} mean (${app.trends.baselines['30'][k].days}/30)`]));
    add('Model usage · allocation day (account)',Object.entries(account.today.neurons_by_model||{}).map(([k,v])=>[k,number(v)]).concat(account.today.neurons_by_model?[]:[['Breakdown','Unavailable']]));
    add('Model usage · rolling 24h (application)',Object.entries(app?.current.neurons_by_model||{}).map(([k,v])=>[k,number(v)]).concat(app?.current.neurons_by_model?[]:[['Breakdown','Unavailable']]));
    $('metricDetails').replaceChildren(...sections);
  }
  function render() {
    const [account,app]=selected(); if(!account)return;
    const nextKey=`${account.id}/${app?.id||''}`;
    if(nextKey!==contextKey)rememberOpen();contextKey=nextKey;
    $('cloudDetail').hidden=false;
    executive(account,app);renderIncidents(account,app);renderCharts(account,app);details(account,app);
    $('windowNote').textContent=`Daily dates are UTC · ${localZone()} timestamps · allocation reset ${formatTime(account.capacity.reset_at)} (${account.capacity.reset_at.slice(11,16)} UTC) · hollow daily points mark partial periods; gaps mark missing fields.`;
  }
  async function refresh() {
    if(refreshing)return;refreshing=true;
    try {
      const response=await fetch(synthetic?'./cloud_services_synthetic.json':'./cloud_services.json',{cache:'no-store'});
      if(!response.ok)throw Error('Artifact unavailable');const payload=await response.text();const next=JSON.parse(payload);
      if(next.schema_version!==1||next.synthetic!==synthetic||!Array.isArray(next.accounts))throw Error('Invalid artifact');
      const expired=!synthetic&&next.expires_at&&new Date(next.expires_at)<new Date()&&next.status!=='not_configured';
      $('cloudStatus').textContent=synthetic?`SYNTHETIC DATA · ${next.scenario||'Preview'} · ${formatTime(next.observed_through)} ${localZone()}`:next.status==='not_configured'?'Not configured':expired?'Collection artifact stale':`Covered through ${formatTime(next.observed_through)} ${localZone()}`;
      if(expired||next.status==='not_configured'||next.projection_version!==2||!next.accounts.length){$('cloudOverview').hidden=true;$('cloudDetail').hidden=true;$('configurationNote').hidden=false;$('configurationNote').textContent=expired?'The collection artifact has expired. Operational evidence is stale.':next.status==='not_configured'?'Cloud Services is not configured. Review the synthetic preview.':'Cloud Services projection requires refresh.';return;}
      $('configurationNote').hidden=true;$('cloudOverview').hidden=false;
      if(payload===lastPayload&&!$('cloudDetail').hidden)return;
      restoreChartFocus=document.activeElement?.dataset?.chartId||null;rememberOpen();lastPayload=payload;artifact=next;context();
    }catch(error){$('cloudStatus').textContent=synthetic?'SYNTHETIC DATA · Preview unavailable':'Cloud Services unavailable';$('cloudOverview').hidden=true;$('cloudDetail').hidden=true;$('configurationNote').hidden=false;$('configurationNote').textContent=synthetic?'Generate the isolated synthetic fixture to preview Cloud Services.':'The local Cloud Services artifact could not be loaded.';}
    finally{refreshing=false;}
  }
  $('accountSelect').addEventListener('change',()=>{rememberOpen();accountId=$('accountSelect').value;appId=null;context();});
  $('appSelect').addEventListener('change',()=>{rememberOpen();appId=$('appSelect').value;context();});
  $('rangeSelect').addEventListener('change',()=>{rememberOpen();render();});
  $('zoneSelect').addEventListener('change',()=>{rememberOpen();render();lastPayload=null;refresh();});
  refresh();setInterval(refresh,60000);
})();
