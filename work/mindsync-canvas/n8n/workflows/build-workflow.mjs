import fs from 'node:fs';

const workflowPath = new URL('./mindsync-local-canvas.json', import.meta.url);
const workflow = JSON.parse(fs.readFileSync(workflowPath, 'utf8'));

const videoModels = [
  '使用默认模型',
  'Seedance 2.0 Fast',
  'Seedance 2.5 支持全能参考 / 首尾帧 new',
  'Seedance 2.0 Fast 支持全能参考 / 首尾帧',
  'Seedance 2.0 Mini 支持全能参考 / 首尾帧',
  'Seedance 2.0 支持全能参考 / 首尾帧',
  'Seedance-1.5-Pro 仅支持首尾帧',
  'Sora-2 仅支持首尾帧',
  'Veo-3.1 仅支持首尾帧',
  'Wan2.6-I2V 仅支持首尾帧',
  '可灵 V3 仅支持首尾帧',
  '可灵 V3 全能版 支持全能参考 / 首尾帧',
  'Gemini-Omni 支持文生 / 图生 / 视频编辑',
  'HappyHorse 支持图片 / 视频参考',
];
const imageModels = [
  '使用默认模型',
  'Doubao-Seedream-5.0-Pro',
  'gpt-image-2 图片生成',
  'Doubao-Seedream-5.0-Pro 默认通道 new',
  'Qwen-Image-3.0 图片生成',
  'Qwen-Image-3.0-Pro 图片生成',
  'Nano-Banana 图片生成',
  'Nano-Banana-Pro 图片生成',
  'Nano-Banana-2 图片生成',
  '可灵 V3 图片生成',
  '可灵 V3 全能版 图片生成',
];
const videoRatios = ['9:16', '3:4', '1:1', '4:3', '16:9', '21:9'];
const imageRatios = ['1:1', '3:4', '4:3', '16:9', '9:16', '2:3', '3:2', '21:9'];
const durationRange = (minimum, maximum) => Array.from(
  { length: maximum - minimum + 1 },
  (_, index) => String(index + minimum),
);
const videoDurationOptions = {
  '使用默认模型': durationRange(4, 15),
  'Seedance 2.0 Fast': durationRange(4, 15),
  'Seedance 2.5 支持全能参考 / 首尾帧 new': durationRange(4, 30),
  'Seedance 2.0 Fast 支持全能参考 / 首尾帧': durationRange(4, 15),
  'Seedance 2.0 Mini 支持全能参考 / 首尾帧': durationRange(4, 15),
  'Seedance 2.0 支持全能参考 / 首尾帧': durationRange(4, 15),
  'Seedance-1.5-Pro 仅支持首尾帧': durationRange(4, 12),
  'Sora-2 仅支持首尾帧': ['4', '8', '12'],
  'Veo-3.1 仅支持首尾帧': ['4', '6', '8'],
  'Wan2.6-I2V 仅支持首尾帧': durationRange(2, 15),
  '可灵 V3 仅支持首尾帧': durationRange(3, 15),
  '可灵 V3 全能版 支持全能参考 / 首尾帧': durationRange(3, 15),
  'Gemini-Omni 支持文生 / 图生 / 视频编辑': durationRange(3, 10),
  'HappyHorse 支持图片 / 视频参考': durationRange(4, 15),
};
const videoCounts = Array.from({ length: 5 }, (_, index) => String(index + 1));
const imageCounts = Array.from({ length: 10 }, (_, index) => String(index + 1));
const videoCapabilities = Object.fromEntries(videoModels.slice(1).map((model) => [model, {
  ratios: videoRatios,
  resolutions: ['480p', '720p'],
  durations: videoDurationOptions[model],
}]));
const imageCapabilities = Object.fromEntries(imageModels.slice(1).map((model) => [model, {
  ratios: imageRatios,
  resolutions: ['2K', '3K'],
}]));

const optionValues = (values) => ({ values: values.map((option) => ({ option })) });
const dropdown = (fieldLabel, fieldName, values, defaultValue) => ({
  fieldLabel,
  fieldName,
  fieldType: 'dropdown',
  fieldOptions: optionValues(values),
  requiredField: true,
  defaultValue,
});
const optionalDropdown = (fieldLabel, fieldName, values, defaultValue) => ({
  ...dropdown(fieldLabel, fieldName, values, defaultValue),
  requiredField: false,
});
const confirmField = {
  fieldLabel: '确认创建并消耗额度',
  fieldName: 'confirm',
  fieldType: 'checkbox',
  fieldOptions: optionValues(['true']),
  limitSelection: 'exact',
  numberOfSelections: 1,
  requiredField: true,
};
const subtitleConfirmField = {
  fieldLabel: '确认上传并开始去字幕处理',
  fieldName: 'confirm',
  fieldType: 'checkbox',
  fieldOptions: optionValues(['true']),
  limitSelection: 'exact',
  numberOfSelections: 1,
  requiredField: true,
};

const modelField = (models, defaultValue) => ({
  fieldLabel: '模型',
  fieldName: 'model',
  fieldType: 'dropdown',
  fieldOptions: optionValues(models),
  requiredField: true,
  defaultValue,
});

const modelForm = (kind, models, id, name, position) => ({
  parameters: {
    operation: 'page',
    defineForm: 'fields',
    formFields: { values: [
      { fieldName: 'kind', fieldType: 'hiddenField', fieldValue: kind },
      modelField(models, models[1]),
    ] },
    options: { formTitle: kind === 'video' ? 'MindSync 视频模型' : 'MindSync 图片模型', buttonLabel: '下一步' },
  },
  id,
  name,
  type: 'n8n-nodes-base.form',
  typeVersion: 2.5,
  position,
});

const capabilityForm = (kind, model, index) => {
  const image = kind === 'image';
  const id = `${kind}-capability-${index}`;
  const safeModel = model === '使用默认模型' ? '' : model;
  const capabilities = image
    ? imageCapabilities[safeModel || 'Doubao-Seedream-5.0-Pro']
    : videoCapabilities[safeModel || 'Seedance 2.0 Fast'];
  const values = [
    { fieldName: 'kind', fieldType: 'hiddenField', fieldValue: kind },
    { fieldName: 'model', fieldType: 'hiddenField', fieldValue: safeModel },
    { fieldLabel: '模糊需求 / 指令', fieldName: 'request', fieldType: 'textarea', requiredField: true },
    { fieldLabel: '提示词补充（可选）', fieldName: 'prompt', fieldType: 'textarea' },
    ...(!image ? [{ fieldLabel: 'IP 角色（用于成片命名）', fieldName: 'ip_role', fieldType: 'text', requiredField: true }] : []),
    { fieldLabel: '素材路径（可选，逗号分隔）', fieldName: 'assets', fieldType: 'text' },
    dropdown('素材策略', 'asset_strategy', ['自动选择', '手动指定', '不使用素材'], '自动选择'),
  ];
  if (!image) {
    const referenceModes = model.includes('仅支持首尾帧')
      ? ['自动选择', '首尾帧']
      : ['自动选择', '全能参考', '首尾帧'];
    values.push(dropdown('参考模式', 'reference_mode', referenceModes, '自动选择'));
  }
  values.push(
    dropdown('比例', 'ratio', capabilities.ratios, '9:16'),
    dropdown('分辨率', 'resolution', capabilities.resolutions, image ? '2K' : '720p'),
  );
  if (!image) {
    values.push(
      dropdown('生成数量', 'count', videoCounts, '1'),
      dropdown('视频时长秒数', 'duration_seconds', capabilities.durations, capabilities.durations[0]),
    );
  } else {
    values.push(dropdown('生成数量', 'count', imageCounts, '1'));
  }
  values.push(confirmField);
  return {
    parameters: {
      operation: 'page',
      defineForm: 'fields',
      formFields: { values },
      options: { formTitle: image ? `MindSync 图片参数：${model}` : `MindSync 视频参数：${model}`, buttonLabel: '提交生成' },
    },
    id,
    name: image ? `图片能力：${model}` : `视频能力：${model}`,
    type: 'n8n-nodes-base.form',
    typeVersion: 2.5,
    position: [160 + (index % 4) * 260, image ? 400 + Math.floor(index / 4) * 220 : 400 + Math.floor(index / 4) * 220],
  };
};

const subtitleForm = {
  parameters: {
    operation: 'page',
    defineForm: 'fields',
    formFields: { values: [
      { fieldName: 'kind', fieldType: 'hiddenField', fieldValue: 'subtitle_removal' },
      { fieldLabel: '视频路径', fieldName: 'video_path', fieldType: 'text', requiredField: true },
      subtitleConfirmField,
    ] },
    options: { formTitle: 'MindSync 去字幕', buttonLabel: '提交处理' },
  },
  id: 'subtitle-removal-form',
  name: '去字幕参数',
  type: 'n8n-nodes-base.form',
  typeVersion: 2.5,
  position: [-260, 240],
};

const feishuForm = {
  parameters: {
    operation: 'page',
    defineForm: 'fields',
    formFields: { values: [
      { fieldName: 'kind', fieldType: 'hiddenField', fieldValue: 'feishu_extract' },
      { fieldLabel: '飞书链接（Sheets / 文档 / Wiki）', fieldName: 'feishu_url', fieldType: 'text', requiredField: true },
      { fieldLabel: '工作表名称或 ID（Sheets 可选）', fieldName: 'sheet_name', fieldType: 'text' },
      dropdown('最多读取行数', 'max_rows', ['50', '100', '300', '500', '1000'], '300'),
    ] },
    options: { formTitle: '飞书内容提取（只读审核）', buttonLabel: '提取并生成审核计划' },
  },
  id: 'feishu-extract-form',
  name: '飞书提取参数',
  type: 'n8n-nodes-base.form',
  typeVersion: 2.5,
  position: [-260, 360],
};

const feishuRequestSwitch = {
  parameters: { rules: { values: [
    {
      conditions: { options: { caseSensitive: true, leftValue: '', typeValidation: 'strict' }, conditions: [
        { leftValue: '={{ $json.feishu ? "feishu_extract" : "generate" }}', rightValue: 'generate', operator: { type: 'string', operation: 'equals' } },
      ] }, renameOutput: true, outputKey: 'generation',
    },
    {
      conditions: { options: { caseSensitive: true, leftValue: '', typeValidation: 'strict' }, conditions: [
        { leftValue: '={{ $json.feishu ? "feishu_extract" : "generate" }}', rightValue: 'feishu_extract', operator: { type: 'string', operation: 'equals' } },
      ] }, renameOutput: true, outputKey: 'feishu_extract',
    },
  ] }, options: { fallbackOutput: 'extra' } },
  id: 'route-after-normalise',
  name: '区分提取与生成',
  type: 'n8n-nodes-base.switch',
  typeVersion: 3.2,
  position: [220, -20],
};

const feishuExtractHttp = {
  parameters: {
    method: 'POST',
    url: 'http://127.0.0.1:8787/v1/feishu/extract',
    sendBody: true,
    contentType: 'json',
    specifyBody: 'json',
    jsonBody: '={{ JSON.stringify($json.feishu) }}',
    options: { response: { response: { neverError: true, responseFormat: 'json' } } },
  },
  id: 'extract-feishu',
  name: '读取飞书内容',
  type: 'n8n-nodes-base.httpRequest',
  typeVersion: 4.2,
  position: [480, 80],
};

const feishuResult = {
  parameters: {
    jsCode: "const failure = $json.detail;\nif (failure && typeof failure === 'object' && failure.code) { return [{ json: { status: 'review_required', review_required: true, source_type: 'feishu', error: failure, warnings: [failure.message || 'Feishu extraction needs attention.'], storage_path: '', plan: null } }]; }\nconst summary = $json.summary || {};\nconst source = $json.source || {};\nreturn [{ json: { status: 'review_required', title: source.title || '', source_type: source.type || '', sheet_name: source.sheet_name || null, rows: summary.row_count || 0, script_rows: summary.script_rows || 0, rows_with_warnings: summary.rows_with_warnings || 0, warnings: $json.warnings || [], review_required: true, storage_path: $json.storage_path || '', plan: $json } }];",
  },
  id: 'feishu-result',
  name: '飞书提取结果（需审核）',
  type: 'n8n-nodes-base.code',
  typeVersion: 2,
  position: [720, 80],
};

const batchItemFields = (durations) => Array.from({ length: 10 }, (_, index) => {
  const number = index + 1;
  return [
    { fieldLabel: `第 ${number} 段名称（可选）`, fieldName: `item_${number}_name`, fieldType: 'text' },
    { fieldLabel: `第 ${number} 段提示词${number === 1 ? '' : '（不生成可留空）'}`, fieldName: `item_${number}_prompt`, fieldType: 'textarea', requiredField: number === 1 },
    (number === 1
      ? dropdown(`第 ${number} 段时长`, `item_${number}_duration`, durations, durations[0])
      : optionalDropdown(`第 ${number} 段时长`, `item_${number}_duration`, durations, durations[0])),
    (number === 1
      ? dropdown(`第 ${number} 段生成数量`, `item_${number}_count`, videoCounts, '1')
      : optionalDropdown(`第 ${number} 段生成数量`, `item_${number}_count`, videoCounts, '1')),
  ];
}).flat();

const batchCapabilityForm = (model, index) => {
  const safeModel = model === '使用默认模型' ? '' : model;
  const actualModel = safeModel || 'Seedance 2.0 Fast';
  const capabilities = videoCapabilities[actualModel];
  const referenceModes = model.includes('仅支持首尾帧')
    ? ['首尾帧']
    : ['全能参考', '首尾帧'];
  return {
    parameters: {
      operation: 'page',
      defineForm: 'fields',
      formFields: { values: [
        { fieldName: 'kind', fieldType: 'hiddenField', fieldValue: 'video_batch' },
        { fieldName: 'model', fieldType: 'hiddenField', fieldValue: safeModel },
        { fieldLabel: 'IP 角色（用于成片命名）', fieldName: 'ip_role', fieldType: 'text', requiredField: true },
        { fieldLabel: '参考素材路径（逗号分隔，顺序即 @图片1 / @视频1 / @音频1）', fieldName: 'assets', fieldType: 'text' },
        dropdown('素材策略', 'asset_strategy', ['手动指定', '不使用素材'], '手动指定'),
        dropdown('参考模式', 'reference_mode', referenceModes, referenceModes[0]),
        dropdown('比例', 'ratio', capabilities.ratios, '9:16'),
        dropdown('分辨率', 'resolution', capabilities.resolutions, '720p'),
        dropdown('声音', 'mute_mode', ['保持网站默认', '静音', '有声'], '保持网站默认'),
        ...batchItemFields(capabilities.durations),
      ] },
      options: { formTitle: `MindSync 单会话批量视频：${model}`, buttonLabel: '生成审核计划' },
    },
    id: `video-batch-capability-${index}`,
    name: `批量能力：${model}`,
    type: 'n8n-nodes-base.form',
    typeVersion: 2.5,
    position: [160 + (index % 4) * 280, 1080 + Math.floor(index / 4) * 220],
  };
};

const batchModelNode = {
  ...modelForm('video_batch', videoModels, 'video-batch-model-form', '选择批量视频模型', [-260, 640]),
  parameters: {
    ...modelForm('video_batch', videoModels, 'video-batch-model-form', '选择批量视频模型', [-260, 640]).parameters,
    options: { formTitle: 'MindSync 批量视频模型', buttonLabel: '下一步' },
  },
};
const batchCapabilityNodes = videoModels.map((model, index) => batchCapabilityForm(model, index));
const batchModelSwitch = {
  parameters: { rules: { values: videoModels.map((model, index) => ({
    conditions: { options: { caseSensitive: true, leftValue: '', typeValidation: 'strict' }, conditions: [
      { leftValue: `={{ $json.model || '' }}`, rightValue: model, operator: { type: 'string', operation: 'equals' } },
    ] }, renameOutput: true, outputKey: `model_${index}`,
  })) }, options: { fallbackOutput: 'extra' } },
  id: 'route-video-batch-model',
  name: '按批量视频模型显示能力',
  type: 'n8n-nodes-base.switch',
  typeVersion: 3.2,
  position: [0, 640],
};

const buildBatchReview = {
  parameters: {
    jsCode: `const source = $json;
const model = String(source.model || '').trim() || 'Seedance 2.0 Fast';
const capabilities = ${JSON.stringify(videoCapabilities)}[model];
if (!capabilities) throw new Error('model is not available for video_batch');
const ipRole = String(source.ip_role || '').trim();
if (!ipRole) throw new Error('ip_role is required');
const assets = String(source.assets || '').split(',').map((value) => value.trim()).filter(Boolean);
const strategyMap = { '手动指定': 'manual', '不使用素材': 'none' };
const assetStrategy = strategyMap[String(source.asset_strategy || '手动指定')];
if (!assetStrategy) throw new Error('asset_strategy is invalid');
if (assetStrategy === 'manual' && assets.length === 0) throw new Error('manual asset strategy requires at least one asset');
const items = [];
for (let number = 1; number <= 10; number += 1) {
  const prompt = String(source[\`item_\${number}_prompt\`] || '').trim();
  if (!prompt) continue;
  const duration = Number(source[\`item_\${number}_duration\`]);
  const count = Number(source[\`item_\${number}_count\`] || 1);
  if (!Number.isInteger(duration) || !capabilities.durations.includes(String(duration))) throw new Error(\`item \${number} duration is not supported by \${model}\`);
  if (!Number.isInteger(count) || count < 1 || count > 5) throw new Error(\`item \${number} count must be 1 to 5\`);
  items.push({ name: String(source[\`item_\${number}_name\`] || '').trim() || \`第\${number}段\`, prompt, duration_seconds: duration, count });
}
if (items.length === 0) throw new Error('at least one batch item is required');
const body = {
  ip_role: ipRole,
  assets: assetStrategy === 'none' ? [] : assets,
  asset_strategy: assetStrategy,
  model,
  reference_mode: String(source.reference_mode || '全能参考'),
  ratio: String(source.ratio || '9:16'),
  resolution: String(source.resolution || '720p'),
  items,
};
if (source.mute_mode === '静音') body.mute = true;
if (source.mute_mode === '有声') body.mute = false;
return [{ json: { body, idempotencyKey: \`n8n-batch-review-\${$execution.id}\` } }];`,
  },
  id: 'build-video-batch-review',
  name: '构建批量审核计划',
  type: 'n8n-nodes-base.code',
  typeVersion: 2,
  position: [1380, 720],
};

const prepareBatchFormHttp = {
  parameters: {
    method: 'POST',
    url: 'http://127.0.0.1:8787/v1/batches/prepare',
    sendHeaders: true,
    headerParameters: { parameters: [{ name: 'Idempotency-Key', value: '={{ $json.idempotencyKey }}' }] },
    sendBody: true,
    contentType: 'json',
    specifyBody: 'json',
    jsonBody: '={{ JSON.stringify($json.body) }}',
    options: {},
  },
  id: 'prepare-video-batch-form',
  name: '保存批量审核计划',
  type: 'n8n-nodes-base.httpRequest',
  typeVersion: 4.2,
  position: [1620, 720],
};

const formatBatchReview = {
  parameters: {
    jsCode: `const batch = $json;
const escape = (value) => String(value ?? '').replace(/[&<>\"']/g, (character) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '\"': '&quot;', "'": '&#39;' })[character]);
const counters = { image: 0, video: 0, audio: 0, other: 0 };
const assets = (batch.assets || []).map((value) => {
  const path = String(value);
  const type = /\.(png|jpe?g|webp|gif|heic)$/i.test(path) ? 'image' : /\.(mp4|mov|m4v|webm)$/i.test(path) ? 'video' : /\.(mp3|wav|m4a|aac|flac|ogg)$/i.test(path) ? 'audio' : 'other';
  counters[type] += 1;
  const labels = { image: '图片', video: '视频', audio: '音频', other: '素材' };
  return \`<li><strong>@\${labels[type]}\${counters[type]}</strong> \${escape(value)}</li>\`;
}).join('') || '<li>不使用素材</li>';
const items = (batch.items || []).map((item) => \`<tr><td>\${item.index + 1}</td><td>\${escape(item.name)}</td><td>\${item.duration_seconds}s</td><td>\${item.count || 1}</td><td><code>\${escape(item.prompt_sha256_prefix)}</code></td></tr>\`).join('');
const settings = batch.settings || {};
const reviewHtml = \`<section><p><strong>批次 ID：</strong><code>\${escape(batch.id)}</code></p><p><strong>IP 角色：</strong>\${escape(batch.ip_role)}</p><p><strong>模型：</strong>\${escape(settings.model)}　<strong>参考：</strong>\${escape(settings.reference_mode)}　<strong>比例：</strong>\${escape(settings.ratio)}　<strong>分辨率：</strong>\${escape(settings.resolution)}</p><h3>素材顺序</h3><ol>\${assets}</ol><h3>待提交分段</h3><table><thead><tr><th>#</th><th>名称</th><th>时长</th><th>数量</th><th>提示词摘要</th></tr></thead><tbody>\${items}</tbody></table><p>提交后将只启动一次浏览器会话；第 1 条上传上述素材，后续条目复用素材。任一条身份未知会立即停止剩余提交。</p></section>\`;
return [{ json: { ...batch, review_html: reviewHtml } }];`,
  },
  id: 'format-video-batch-review',
  name: '显示批量审核摘要',
  type: 'n8n-nodes-base.code',
  typeVersion: 2,
  position: [1840, 720],
};

const confirmBatchForm = {
  parameters: {
    operation: 'page',
    defineForm: 'fields',
    formFields: { values: [
      { fieldType: 'html', html: '={{ $json.review_html }}' },
      { fieldName: 'batch_id', fieldType: 'hiddenField', fieldValue: '={{ $json.id }}' },
      {
        fieldLabel: '已核对素材顺序、每段时长和提示词摘要，确认付费提交',
        fieldName: 'confirm',
        fieldType: 'checkbox',
        fieldOptions: optionValues(['true']),
        limitSelection: 'exact',
        numberOfSelections: 1,
        requiredField: true,
      },
    ] },
    options: { formTitle: '审核批量视频计划', buttonLabel: '确认并提交批次' },
  },
  id: 'confirm-video-batch-form',
  name: '确认批量付费提交',
  type: 'n8n-nodes-base.form',
  typeVersion: 2.5,
  position: [2060, 720],
};

const validateBatchConfirmation = {
  parameters: {
    jsCode: `const confirmed = $json.confirm === true || $json.confirm === 'true' || (Array.isArray($json.confirm) && $json.confirm.includes('true'));
if (!confirmed) throw new Error('batch confirmation must be explicitly selected');
const batchId = String($json.batch_id || '').trim();
if (!/^[0-9a-f]{32}$/.test(batchId)) throw new Error('batch_id is invalid');
return [{ json: { batch_id: batchId, body: { confirm: true } } }];`,
  },
  id: 'validate-video-batch-confirmation',
  name: '校验批量确认',
  type: 'n8n-nodes-base.code',
  typeVersion: 2,
  position: [2280, 720],
};

const submitBatchHttp = {
  parameters: {
    method: 'POST',
    url: '=http://127.0.0.1:8787/v1/batches/{{ $json.batch_id }}/submit',
    sendBody: true,
    contentType: 'json',
    specifyBody: 'json',
    jsonBody: '={{ JSON.stringify($json.body) }}',
    options: {},
  },
  id: 'submit-video-batch',
  name: '提交已审核批次',
  type: 'n8n-nodes-base.httpRequest',
  typeVersion: 4.2,
  position: [2500, 720],
};

const waitBatchStatus = {
  parameters: { amount: 5, unit: 'seconds' },
  id: 'wait-video-batch-status',
  name: '等待批量状态',
  type: 'n8n-nodes-base.wait',
  typeVersion: 1.1,
  position: [2720, 720],
};

const getBatchStatus = {
  parameters: { url: '=http://127.0.0.1:8787/v1/batches/{{ $json.id }}', options: {} },
  id: 'get-video-batch-status',
  name: '查询批量状态',
  type: 'n8n-nodes-base.httpRequest',
  typeVersion: 4.2,
  position: [2940, 720],
};

const routeBatchStatus = {
  parameters: { rules: { values: [
    {
      conditions: { options: { caseSensitive: true, leftValue: '', typeValidation: 'strict' }, conditions: [
        { leftValue: '={{ $json.status }}', rightValue: 'completed', operator: { type: 'string', operation: 'equals' } },
      ] }, renameOutput: true, outputKey: 'completed',
    },
    {
      conditions: { options: { caseSensitive: true, leftValue: '', typeValidation: 'strict' }, conditions: [
        { leftValue: '={{ ["submitting", "processing"].includes($json.status) }}', rightValue: true, operator: { type: 'boolean', operation: 'true', singleValue: true } },
      ] }, renameOutput: true, outputKey: 'waiting',
    },
  ] }, options: { fallbackOutput: 'extra' } },
  id: 'route-video-batch-status',
  name: '按批量状态分流',
  type: 'n8n-nodes-base.switch',
  typeVersion: 3.2,
  position: [3160, 720],
};

const completedBatchResult = {
  parameters: {
    jsCode: `const files = ($json.items || []).map((item) => ({ index: item.index, name: item.name, status: item.status, job_id: item.job?.id || null, task_id: item.job?.remote_task_id || null, path: item.job?.result?.path || null, file: item.job?.result?.download_url ? \`http://127.0.0.1:8787\${item.job.result.download_url}\` : null }));
return [{ json: { batch_id: $json.id, status: $json.status, ip_role: $json.ip_role, files } }];`,
  },
  id: 'completed-video-batch-result',
  name: '完成批量结果',
  type: 'n8n-nodes-base.code',
  typeVersion: 2,
  position: [3400, 600],
};

const failedBatchResult = {
  parameters: {
    jsCode: `const error = $json.error || { code: String($json.status || 'UNKNOWN'), message: 'MindSync batch stopped.' };
throw new Error(\`\${error.code}: \${error.message}\`);`,
  },
  id: 'failed-video-batch-result',
  name: '报告批量失败',
  type: 'n8n-nodes-base.code',
  typeVersion: 2,
  position: [3400, 840],
};

const webhookKindSwitch = {
  parameters: { rules: { values: [
    {
      conditions: { options: { caseSensitive: true, leftValue: '', typeValidation: 'strict' }, conditions: [
        { leftValue: '={{ ($json.body?.kind || $json.body?.generation_type || "") !== "video_batch" }}', rightValue: true, operator: { type: 'boolean', operation: 'true', singleValue: true } },
      ] }, renameOutput: true, outputKey: 'regular',
    },
    {
      conditions: { options: { caseSensitive: true, leftValue: '', typeValidation: 'strict' }, conditions: [
        { leftValue: '={{ $json.body?.kind || $json.body?.generation_type || "" }}', rightValue: 'video_batch', operator: { type: 'string', operation: 'equals' } },
      ] }, renameOutput: true, outputKey: 'video_batch',
    },
  ] }, options: { fallbackOutput: 'extra' } },
  id: 'route-webhook-kind',
  name: '路由 Webhook 类型',
  type: 'n8n-nodes-base.switch',
  typeVersion: 3.2,
  position: [-560, 100],
};

const buildBatchWebhook = {
  parameters: {
    jsCode: `const source = $json.body;
const action = String(source.action || (source.batch_id ? 'submit' : 'prepare'));
if (action === 'submit') {
  if (source.confirm !== true) throw new Error('video_batch submit requires JSON boolean confirm: true');
  const batchId = String(source.batch_id || '').trim();
  if (!/^[0-9a-f]{32}$/.test(batchId)) throw new Error('batch_id is invalid');
  return [{ json: { route: 'submit', batch_id: batchId, body: { confirm: true } } }];
}
if (action !== 'prepare') throw new Error('video_batch action must be prepare or submit');
const idempotencyKey = String(source.idempotency_key || '').trim();
if (!/^[A-Za-z0-9._:-]{1,200}$/.test(idempotencyKey)) throw new Error('video_batch prepare requires a stable idempotency_key');
const model = String(source.model || '').trim() || 'Seedance 2.0 Fast';
const capabilities = ${JSON.stringify(videoCapabilities)}[model];
if (!capabilities) throw new Error('model is not available for video_batch');
if (!Array.isArray(source.items) || source.items.length < 1 || source.items.length > 50) throw new Error('items must contain 1 to 50 entries');
const items = source.items.map((item, index) => {
  const prompt = String(item.prompt || '').trim();
  const duration = Number(item.duration_seconds);
  const count = item.count === undefined ? 1 : Number(item.count);
  if (!prompt) throw new Error(\`items[\${index}].prompt is required\`);
  if (!Number.isInteger(duration) || !capabilities.durations.includes(String(duration))) throw new Error(\`items[\${index}].duration_seconds is not supported by \${model}\`);
  if (!Number.isInteger(count) || count < 1 || count > 5) throw new Error(\`items[\${index}].count must be 1 to 5\`);
  return { name: String(item.name || ''), prompt, duration_seconds: duration, count };
});
const assetStrategy = String(source.asset_strategy || 'manual');
if (!['manual', 'none'].includes(assetStrategy)) throw new Error('asset_strategy must be manual or none');
const assets = (Array.isArray(source.assets) ? source.assets : []).map((value) => String(value).trim()).filter(Boolean);
if (assetStrategy === 'none' && assets.length) throw new Error('asset_strategy none cannot include assets');
const body = { ip_role: String(source.ip_role || '').trim(), assets, asset_strategy: assetStrategy, model, reference_mode: String(source.reference_mode || '全能参考'), ratio: String(source.ratio || '9:16'), resolution: String(source.resolution || '720p'), items };
if (!body.ip_role) throw new Error('ip_role is required');
if (source.mute === true || source.mute === false) body.mute = source.mute;
return [{ json: { route: 'prepare', body, idempotencyKey } }];`,
  },
  id: 'build-video-batch-webhook',
  name: '构建批量 Webhook 请求',
  type: 'n8n-nodes-base.code',
  typeVersion: 2,
  position: [-340, 180],
};

const routeBatchWebhookAction = {
  parameters: { rules: { values: ['prepare', 'submit'].map((action) => ({
    conditions: { options: { caseSensitive: true, leftValue: '', typeValidation: 'strict' }, conditions: [
      { leftValue: '={{ $json.route }}', rightValue: action, operator: { type: 'string', operation: 'equals' } },
    ] }, renameOutput: true, outputKey: action,
  })) }, options: { fallbackOutput: 'extra' } },
  id: 'route-video-batch-webhook-action',
  name: '路由批量 Webhook 操作',
  type: 'n8n-nodes-base.switch',
  typeVersion: 3.2,
  position: [-100, 180],
};

const prepareBatchWebhookHttp = {
  ...prepareBatchFormHttp,
  id: 'prepare-video-batch-webhook',
  name: 'Webhook 保存批量审核计划',
  position: [140, 180],
};

const submitBatchWebhookHttp = {
  ...submitBatchHttp,
  id: 'submit-video-batch-webhook',
  name: 'Webhook 提交已审核批次',
  position: [140, 300],
};

const existing = new Map(workflow.nodes.map((node) => [node.id, node]));
const waitNode = existing.get('wait-status');
if (waitNode) {
  waitNode.parameters.amount = 5;
  waitNode.parameters.unit = 'seconds';
}
const generatedNode = (node) => node.id.startsWith('video-capability-') || node.id.startsWith('image-capability-') || node.id.startsWith('video-batch-capability-') || [
  'video-model-form', 'image-model-form', 'subtitle-removal-form', 'feishu-extract-form',
  'route-video-model', 'route-image-model', 'route-after-normalise', 'extract-feishu',
  'feishu-result', 'video-batch-model-form', 'route-video-batch-model',
  'build-video-batch-review', 'prepare-video-batch-form', 'format-video-batch-review',
  'confirm-video-batch-form', 'validate-video-batch-confirmation', 'submit-video-batch',
  'wait-video-batch-status', 'get-video-batch-status', 'route-video-batch-status',
  'completed-video-batch-result', 'failed-video-batch-result', 'route-webhook-kind',
  'build-video-batch-webhook', 'route-video-batch-webhook-action',
  'prepare-video-batch-webhook', 'submit-video-batch-webhook',
].includes(node.id);
const baseNodes = workflow.nodes.filter((node) => !['video-parameters-form', 'image-parameters-form'].includes(node.id) && !generatedNode(node));
const videoModelNode = modelForm('video', videoModels, 'video-model-form', '选择视频模型', [-260, -220]);
const imageModelNode = modelForm('image', imageModels, 'image-model-form', '选择图片模型', [-260, 80]);
const videoCapabilityNodes = videoModels.map((model, index) => capabilityForm('video', model, index));
const imageCapabilityNodes = imageModels.map((model, index) => capabilityForm('image', model, index));
const videoSwitch = {
  parameters: { rules: { values: videoModels.map((model, index) => ({
    conditions: { options: { caseSensitive: true, leftValue: '', typeValidation: 'strict' }, conditions: [
      { leftValue: `={{ $json.model || '' }}`, rightValue: model, operator: { type: 'string', operation: 'equals' } },
    ] }, renameOutput: true, outputKey: `model_${index}`,
  })) }, options: { fallbackOutput: 'extra' } },
  id: 'route-video-model', name: '按视频模型显示能力', type: 'n8n-nodes-base.switch', typeVersion: 3.2, position: [0, -220],
};
const imageSwitch = {
  parameters: { rules: { values: imageModels.map((model, index) => ({
    conditions: { options: { caseSensitive: true, leftValue: '', typeValidation: 'strict' }, conditions: [
      { leftValue: `={{ $json.model || '' }}`, rightValue: model, operator: { type: 'string', operation: 'equals' } },
    ] }, renameOutput: true, outputKey: `model_${index}`,
  })) }, options: { fallbackOutput: 'extra' } },
  id: 'route-image-model', name: '按图片模型显示能力', type: 'n8n-nodes-base.switch', typeVersion: 3.2, position: [0, 80],
};

const formTrigger = existing.get('form-trigger');
formTrigger.parameters.formTitle = 'MindSync 本地任务';
formTrigger.parameters.formDescription = '选择任务类型。';
formTrigger.parameters.formFields.values[0].fieldLabel = '任务类型';
formTrigger.parameters.formFields.values[0].fieldOptions = optionValues(['video', 'image', 'video_batch', 'subtitle_removal', 'feishu_extract']);

const kindSwitch = existing.get('route-generation-kind');
const kindRule = (kind) => ({
  conditions: { options: { caseSensitive: true, leftValue: '', typeValidation: 'strict' }, conditions: [
    { leftValue: '={{ $json.kind || $json["任务类型"] || $json["生成类型"] || $json["类型"] }}', rightValue: kind, operator: { type: 'string', operation: 'equals' } },
  ] },
  renameOutput: true,
  outputKey: kind,
});
kindSwitch.parameters.rules.values = ['video', 'image', 'video_batch', 'subtitle_removal', 'feishu_extract'].map(kindRule);
existing.get('invalid-generation-kind').parameters.jsCode = "throw new Error('kind must be video, image, video_batch, subtitle_removal, or feishu_extract');";

workflow.nodes = [
  ...baseNodes,
  videoModelNode,
  imageModelNode,
  batchModelNode,
  subtitleForm,
  feishuForm,
  videoSwitch,
  imageSwitch,
  batchModelSwitch,
  feishuRequestSwitch,
  feishuExtractHttp,
  feishuResult,
  buildBatchReview,
  prepareBatchFormHttp,
  formatBatchReview,
  confirmBatchForm,
  validateBatchConfirmation,
  submitBatchHttp,
  waitBatchStatus,
  getBatchStatus,
  routeBatchStatus,
  completedBatchResult,
  failedBatchResult,
  webhookKindSwitch,
  buildBatchWebhook,
  routeBatchWebhookAction,
  prepareBatchWebhookHttp,
  submitBatchWebhookHttp,
  ...videoCapabilityNodes,
  ...imageCapabilityNodes,
  ...batchCapabilityNodes,
];
const connections = workflow.connections;
connections['按生成类型显示模型'].main = [
  [{ node: '选择视频模型', type: 'main', index: 0 }],
  [{ node: '选择图片模型', type: 'main', index: 0 }],
  [{ node: '选择批量视频模型', type: 'main', index: 0 }],
  [{ node: '去字幕参数', type: 'main', index: 0 }],
  [{ node: '飞书提取参数', type: 'main', index: 0 }],
  [{ node: '报告无效生成类型', type: 'main', index: 0 }],
];
delete connections['视频参数与模型'];
delete connections['图片参数与模型'];
connections['选择视频模型'] = { main: [[{ node: '按视频模型显示能力', type: 'main', index: 0 }]] };
connections['选择图片模型'] = { main: [[{ node: '按图片模型显示能力', type: 'main', index: 0 }]] };
connections['选择批量视频模型'] = { main: [[{ node: '按批量视频模型显示能力', type: 'main', index: 0 }]] };
connections['按视频模型显示能力'] = { main: videoCapabilityNodes.map((node) => [{ node: node.name, type: 'main', index: 0 }]).concat([[{ node: '报告无效生成类型', type: 'main', index: 0 }]]) };
connections['按图片模型显示能力'] = { main: imageCapabilityNodes.map((node) => [{ node: node.name, type: 'main', index: 0 }]).concat([[{ node: '报告无效生成类型', type: 'main', index: 0 }]]) };
connections['按批量视频模型显示能力'] = { main: batchCapabilityNodes.map((node) => [{ node: node.name, type: 'main', index: 0 }]).concat([[{ node: '报告无效生成类型', type: 'main', index: 0 }]]) };
for (const node of [...videoCapabilityNodes, ...imageCapabilityNodes]) connections[node.name] = { main: [[{ node: '校验并构建请求', type: 'main', index: 0 }]] };
for (const node of batchCapabilityNodes) connections[node.name] = { main: [[{ node: '构建批量审核计划', type: 'main', index: 0 }]] };
connections['去字幕参数'] = { main: [[{ node: '校验并构建请求', type: 'main', index: 0 }]] };
connections['飞书提取参数'] = { main: [[{ node: '校验并构建请求', type: 'main', index: 0 }]] };

const oldNormalise = existing.get('normalise-request');
oldNormalise.parameters.jsCode = `const fromWebhook = Boolean($json.body && typeof $json.body === 'object');
const source = fromWebhook ? $json.body : $json;
const kind = source.kind || source.generation_type || source['任务类型'] || source['生成类型'] || source['类型'];
if (!['video', 'image', 'subtitle_removal', 'feishu_extract'].includes(kind)) throw new Error('kind must be video, image, subtitle_removal, or feishu_extract');
if (kind === 'feishu_extract') {
  const url = String(source.feishu_url || source.url || '').trim();
  const prefix = 'https://';
  if (!url.startsWith(prefix)) throw new Error('feishu_url must be an HTTPS Feishu or Lark link');
  const authorityEnd = url.indexOf('/', prefix.length);
  const authority = (authorityEnd === -1 ? url.slice(prefix.length) : url.slice(prefix.length, authorityEnd)).split('@').pop().split(':')[0].toLowerCase();
  const validHost = authority === 'feishu.cn' || authority.endsWith('.feishu.cn') || authority === 'larksuite.com' || authority.endsWith('.larksuite.com');
  if (!validHost) throw new Error('feishu_url must be an HTTPS Feishu or Lark link');
  const sheetName = String(source.sheet_name || '').trim();
  const maxRows = Number(source.max_rows || 300);
  if (!Number.isInteger(maxRows) || maxRows < 1 || maxRows > 1000) throw new Error('max_rows must be between 1 and 1000');
  return [{ json: { feishu: { url, ...(sheetName ? { sheet_name: sheetName } : {}), max_rows: maxRows }, context: { workflow_execution_id: $execution.id, kind, review_required: true } } }];
}
const confirmed = fromWebhook ? source.confirm === true : source.confirm === true || source.confirm === 'true' || (Array.isArray(source.confirm) && source.confirm.includes('true'));
if (!confirmed) throw new Error('confirm must be explicitly selected as true');
const rawAssets = Array.isArray(source.assets)
  ? source.assets
  : (kind === 'subtitle_removal' && source.video_path
    ? [source.video_path]
    : String(source.assets || '').split(','));
const assets = rawAssets.map((item) => String(item).trim()).filter(Boolean);
if (kind === 'subtitle_removal') {
  if (assets.length !== 1) throw new Error('subtitle_removal requires exactly one video path');
  if (!/\.(mp4|mov)$/i.test(assets[0])) throw new Error('subtitle_removal only accepts MP4 or MOV files');
  const body = { kind, prompt: '', assets, asset_strategy: 'manual', confirm: true };
  const context = {
    workflow_execution_id: $execution.id,
    kind,
    model: null,
    ratio: null,
    resolution: null,
    duration_seconds: null,
    assets_count: 1,
    asset_strategy: 'manual',
    reference_mode: null,
    prompt: '',
    confirm: true,
  };
  return [{ json: { body, context, idempotencyKey: \`n8n-\${$execution.id}-\${Date.now()}\` } }];
}
const requestText = String(source.request || source.prompt || '').trim();
if (!requestText) throw new Error('request is required');
const videoCapabilities = ${JSON.stringify(videoCapabilities)};
const imageCapabilities = ${JSON.stringify(imageCapabilities)};
const selectedModel = source.model === undefined || source.model === null ? '' : String(source.model).trim();
const requestedModel = selectedModel === '使用默认模型' ? '' : selectedModel;
const defaultModel = kind === 'video' ? 'Seedance 2.0 Fast' : 'Doubao-Seedream-5.0-Pro';
const capabilities = (kind === 'video' ? videoCapabilities : imageCapabilities)[requestedModel || defaultModel];
if (!capabilities) throw new Error(\`model is not available for \${kind}\`);
const promptSupplement = String(source.prompt || '').trim();
const promptBase = [requestText, promptSupplement].filter(Boolean).join('；');
const prompt = promptBase.length >= 80 ? promptBase : promptBase + '；主体清晰，构图完整，光线自然，细节稳定。' + (kind === 'video' ? '动作连续，镜头运动平滑，时长内保持主体一致。' : '');
const ratio = source.ratio === undefined || source.ratio === null || String(source.ratio).trim() === '' ? undefined : String(source.ratio).trim();
const resolution = source.resolution === undefined || source.resolution === null || String(source.resolution).trim() === '' ? undefined : String(source.resolution).trim();
if (ratio && !capabilities.ratios.includes(ratio)) throw new Error(\`ratio is not supported by model: \${ratio}\`);
if (resolution && !capabilities.resolutions.includes(resolution)) throw new Error(\`resolution is not supported by model: \${resolution}\`);
const durationSeconds = source.duration_seconds === undefined || source.duration_seconds === null || source.duration_seconds === '' ? undefined : Number(source.duration_seconds);
if (kind === 'video' && durationSeconds !== undefined && !capabilities.durations.includes(String(durationSeconds))) throw new Error(\`duration_seconds is not supported by model: \${durationSeconds}\`);
const strategyMap = { '自动选择': 'auto', '手动指定': 'manual', '不使用素材': 'none' };
const assetStrategy = strategyMap[String(source.asset_strategy || '自动选择')] || String(source.asset_strategy || 'manual');
if (!['auto', 'manual', 'none'].includes(assetStrategy)) throw new Error('asset_strategy is invalid');
const referenceMap = { '自动选择': 'auto', auto: 'auto', '全能参考': '全能参考', full: '全能参考', '首尾帧': '首尾帧', first_last: '首尾帧' };
const referenceChoice = referenceMap[String(source.reference_mode || '自动选择').trim()] || String(source.reference_mode || '自动选择').trim();
const onlyFirstLast = (requestedModel || defaultModel).includes('仅支持首尾帧');
const autoFirstLast = onlyFirstLast || /首尾帧|开头|结尾|起始|结束|第一帧|最后一帧|转场|变成/.test(requestText);
const referenceMode = referenceChoice === 'auto' ? (autoFirstLast ? '首尾帧' : '全能参考') : referenceChoice;
if (kind === 'video' && onlyFirstLast && referenceMode !== '首尾帧') throw new Error('model only supports 首尾帧');
const body = { kind, prompt, confirm: true, assets };
const ipRole = String(source.ip_role || '').trim();
if (kind === 'video' && !ipRole) throw new Error('ip_role is required for video delivery naming');
if (ipRole) body.ip_role = ipRole;
if (requestedModel) body.model = requestedModel;
body.asset_strategy = assetStrategy;
body.asset_query = requestText;
body.asset_limit = 3;
if (kind === 'video') body.reference_mode = referenceMode;
for (const [key, value] of [['ratio', ratio], ['resolution', resolution]]) if (value) body[key] = value;
if (source.count !== undefined && source.count !== null && source.count !== '') body.count = Number(source.count);
if (durationSeconds !== undefined) body.duration_seconds = durationSeconds;
if (source.mute === true || source.mute === false) body.mute = source.mute;
const context = {
  workflow_execution_id: $execution.id,
  kind,
  model: requestedModel || defaultModel,
  ratio: ratio || capabilities.ratios[0],
  resolution: resolution || capabilities.resolutions[capabilities.resolutions.length - 1],
  duration_seconds: kind === 'video' ? (durationSeconds ?? Number(capabilities.durations[0])) : null,
  assets_count: assets.length,
  asset_strategy: assetStrategy,
  reference_mode: kind === 'video' ? referenceMode : null,
  ip_role: kind === 'video' ? ipRole : null,
  prompt: prompt,
  confirm: true,
};
return [{ json: { body, context, idempotencyKey: \`n8n-\${$execution.id}-\${Date.now()}\` } }];`;

connections['校验并构建请求'] = { main: [[{ node: '区分提取与生成', type: 'main', index: 0 }]] };
connections['区分提取与生成'] = { main: [[{ node: '提交到 MindSync Bridge', type: 'main', index: 0 }], [{ node: '读取飞书内容', type: 'main', index: 0 }], [{ node: '报告无效生成类型', type: 'main', index: 0 }]] };
connections['读取飞书内容'] = { main: [[{ node: '飞书提取结果（需审核）', type: 'main', index: 0 }]] };

connections['本机 Webhook'] = { main: [[{ node: '路由 Webhook 类型', type: 'main', index: 0 }]] };
connections['路由 Webhook 类型'] = { main: [
  [{ node: '校验并构建请求', type: 'main', index: 0 }],
  [{ node: '构建批量 Webhook 请求', type: 'main', index: 0 }],
  [{ node: '报告无效生成类型', type: 'main', index: 0 }],
] };
connections['构建批量 Webhook 请求'] = { main: [[{ node: '路由批量 Webhook 操作', type: 'main', index: 0 }]] };
connections['路由批量 Webhook 操作'] = { main: [
  [{ node: 'Webhook 保存批量审核计划', type: 'main', index: 0 }],
  [{ node: 'Webhook 提交已审核批次', type: 'main', index: 0 }],
  [{ node: '报告无效生成类型', type: 'main', index: 0 }],
] };

connections['构建批量审核计划'] = { main: [[{ node: '保存批量审核计划', type: 'main', index: 0 }]] };
connections['保存批量审核计划'] = { main: [[{ node: '显示批量审核摘要', type: 'main', index: 0 }]] };
connections['显示批量审核摘要'] = { main: [[{ node: '确认批量付费提交', type: 'main', index: 0 }]] };
connections['确认批量付费提交'] = { main: [[{ node: '校验批量确认', type: 'main', index: 0 }]] };
connections['校验批量确认'] = { main: [[{ node: '提交已审核批次', type: 'main', index: 0 }]] };
connections['提交已审核批次'] = { main: [[{ node: '等待批量状态', type: 'main', index: 0 }]] };
connections['Webhook 提交已审核批次'] = { main: [[{ node: '等待批量状态', type: 'main', index: 0 }]] };
connections['等待批量状态'] = { main: [[{ node: '查询批量状态', type: 'main', index: 0 }]] };
connections['查询批量状态'] = { main: [[{ node: '按批量状态分流', type: 'main', index: 0 }]] };
connections['按批量状态分流'] = { main: [
  [{ node: '完成批量结果', type: 'main', index: 0 }],
  [{ node: '等待批量状态', type: 'main', index: 0 }],
  [{ node: '报告批量失败', type: 'main', index: 0 }],
] };

fs.writeFileSync(workflowPath, JSON.stringify(workflow, null, 2) + '\n');
