// 获取预测结果
function getPrediction(strategy) {
    // 显示预测加载指示器
    document.getElementById('predictionIndicator').style.display = 'block';

    // 获取当前选择的地区
    const region = document.querySelector('.region-btn.active').dataset.region;

    // 预测接口当前仍传公历年份，后端会按当前农历生肖年切换预测取数。
    const year = new Date().getFullYear();

    console.log(`正在获取${strategy}预测结果: 地区=${region}, 年份=${year}`);

    // 发送请求获取预测结果
    const streamParam = strategy === 'ai' ? '&stream=1' : '';
    fetch(`/api/predict?region=${region}&strategy=${strategy}&year=${year}${streamParam}`)
        .then(response => {
            if (!response.ok) {
                throw new Error(`HTTP错误! 状态: ${response.status}`);
            }

            // 检查是否是流式响应
            const contentType = response.headers.get('content-type');
            if (contentType && contentType.includes('text/event-stream')) {
                // 处理流式响应（AI预测）
                return handleStreamingResponse(response, strategy);
            } else {
                // 处理普通JSON响应（其他预测）
                return response.json().then(data => {
                    // 隐藏预测加载指示器
                    document.getElementById('predictionIndicator').style.display = 'none';

                    // 调试信息
                    console.log('预测结果数据:', data);

                    // 检查是否有错误信息
                    if (data.error) {
                        throw new Error(data.error);
                    }

                    // 获取生肖数据
                    if (data.normal && data.normal.length > 0) {
                        // 调用API获取生肖数据，确保与开奖记录使用相同的生肖计算逻辑
                        const numbers = [...data.normal];
                        if (data.special && data.special.number) {
                            numbers.push(data.special.number);
                        }

                        // 确保使用与开奖记录相同的生肖计算逻辑
                        // 获取当前选择的地区和年份
                        const selectedRegion = document.querySelector('.region-btn.active').dataset.region;
                        // 生肖映射按当前年份规则取值。
                        const selectedYear = new Date().getFullYear();

                        return fetch(`/api/get_zodiacs?numbers=${numbers.join(',')}&region=${selectedRegion}&year=${selectedYear}`)
                            .then(response => {
                                if (!response.ok) {
                                    throw new Error(`获取生肖数据失败: ${response.status}`);
                                }
                                return response.json();
                            })
                            .then(zodiacData => {
                                // 添加生肖数据
                                data.normal_zodiacs = zodiacData.normal_zodiacs;
                                if (data.special) {
                                    data.special.sno_zodiac = zodiacData.special_zodiac;
                                }

                                // 显示预测结果
                                displayPrediction(data, strategy);
                            })
                            .catch(error => {
                                console.error('获取生肖数据失败:', error);
                                // 即使没有生肖数据，也显示预测结果
                                displayPrediction(data, strategy);
                            });
                    } else {
                        // 显示预测结果
                        displayPrediction(data, strategy);
                    }
                });
            }
        })
        .catch(error => {
            console.error('获取预测失败:', error);
            document.getElementById('predictionIndicator').style.display = 'none';

            // 显示错误信息
            const predictionResult = document.getElementById('predictionResult');
            predictionResult.style.display = 'flex';

            const predictionContent = document.getElementById('predictionContent');
            predictionContent.innerHTML = `
                <div style="background: rgba(220, 53, 69, 0.1); padding: 15px; border-radius: 10px; text-align: center; color: #dc3545;">
                    <i class="fas fa-exclamation-circle" style="font-size: 2rem; margin-bottom: 10px;"></i>
                    <p>获取预测失败: ${error.message}</p>
                    <button class="modern-btn btn-danger" onclick="location.reload()" style="margin-top: 10px;">
                        <i class="fas fa-sync"></i> 刷新页面
                    </button>
                </div>
            `;
        });
}

function sanitizeAiRecommendationText(text) {
    let sanitized = String(text || '');
    sanitized = sanitized.replace(/```json[\s\S]*?```/gi, '');
    sanitized = sanitized.replace(/```\s*[\s\S]*?```/g, match => {
        return /推荐号码|特码|理由|本期主推/.test(match) ? match : '';
    });
    sanitized = sanitized.replace(/\{\s*"candidates"[\s\S]*?\}\s*/g, '');
    sanitized = sanitized.replace(/\{\s*"normal"\s*:\s*\[[^\]]*\]\s*,\s*"special"\s*:\s*\d+\s*\}\s*/g, '');
    sanitized = sanitized.replace(/^\s*json\s*$/gim, '');
    sanitized = sanitized.replace(/\n{3,}/g, '\n\n').trim();
    return sanitized;
}

function sanitizeMarkdownHtml(html) {
    if (window.DOMPurify) {
        return window.DOMPurify.sanitize(html, { USE_PROFILES: { html: true } });
    }
    const template = document.createElement('template');
    template.innerHTML = html;
    template.content.querySelectorAll('script, iframe, object, embed, link, meta, style').forEach(node => node.remove());
    template.content.querySelectorAll('*').forEach(node => {
        [...node.attributes].forEach(attr => {
            const name = attr.name.toLowerCase();
            const value = String(attr.value || '').trim().toLowerCase();
            if (name.startsWith('on') || value.startsWith('javascript:')) {
                node.removeAttribute(attr.name);
            }
        });
    });
    return template.innerHTML;
}

function renderSafeMarkdown(text) {
    const raw = window.marked ? window.marked.parse(String(text || '')) : String(text || '');
    return sanitizeMarkdownHtml(raw);
}

function loadScriptOnce(src, globalName, callback) {
    if (globalName && window[globalName]) {
        callback();
        return;
    }
    const existing = document.querySelector(`script[src="${src}"]`);
    if (existing) {
        existing.addEventListener('load', callback, { once: true });
        return;
    }
    const script = document.createElement('script');
    script.src = src;
    script.onload = callback;
    document.head.appendChild(script);
}

function ensureMarkdownTools(callback) {
    loadScriptOnce('https://fastly.jsdelivr.net/npm/dompurify@3.2.6/dist/purify.min.js', 'DOMPurify', () => {
        loadScriptOnce('https://fastly.jsdelivr.net/npm/marked/marked.min.js', 'marked', callback);
    });
}

// 处理流式响应
function handleStreamingResponse(response, strategy) {
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let fullText = '';
    let finalResult = null;
    let buffer = '';
    let chunkCount = 0;

    // 显示预测结果容器，准备接收流式内容
    const predictionResult = document.getElementById('predictionResult');
    predictionResult.style.display = 'flex';

    const predictionContent = document.getElementById('predictionContent');

    // 创建流式显示的HTML
    predictionContent.innerHTML = `
        <div style="text-align: center; margin-bottom: 20px;">
            <span style="background: rgba(0, 123, 255, 0.1); color: #007bff; padding: 5px 15px; border-radius: 20px; font-weight: 600;">
                <i class="fas fa-robot"></i> AI智能预测
            </span>
        </div>
        <div id="streamingContent" style="background: var(--theme-surface, rgba(15, 23, 42, 0.88)); color: var(--theme-text-strong, #f8fafc); padding: 15px; border-radius: 10px; border: 1px solid var(--theme-border, rgba(148, 163, 184, 0.14)); min-height: 100px;">
            <div id="streamingText" style="line-height: 1.7; white-space: pre-wrap; color: var(--theme-text-strong, #f8fafc);">
                <div style="display:flex; align-items:center; gap:10px; color:var(--theme-accent, #93c5fd); font-weight:600; margin-bottom:10px;">
                    <span class="streaming-spinner" style="width:14px; height:14px; border:2px solid rgba(147,197,253,0.28); border-top-color:#60a5fa; border-radius:50%; display:inline-block;"></span>
                    <span>AI 正在整理候选并生成分析，请稍候...</span>
                </div>
                <div id="streamingStatus" style="font-size:0.92rem; color:var(--theme-text, #dbe4f0);">
                    正在接收模型输出...
                </div>
            </div>
        </div>
    `;

    const streamingText = document.getElementById('streamingText');
    const streamingStatus = document.getElementById('streamingStatus');

    function renderStreamingStatus() {
        if (!streamingStatus) return;
        const phases = [
            '正在接收模型输出...',
            '正在清洗候选内容...',
            '正在筛选高质量组合...',
            '正在生成最终分析...'
        ];
        const phaseIndex = Math.min(phases.length - 1, Math.floor(chunkCount / 3));
        streamingStatus.innerHTML = `
            <div style="margin-bottom:8px;">${phases[phaseIndex]}</div>
            <div style="font-size:0.82rem; color:var(--theme-accent, #93c5fd);">已接收 ${chunkCount} 段内容，页面将只展示整理后的结果。</div>
        `;
    }

    function extractSsePayload(eventText) {
        if (!eventText.includes('data:')) {
            return eventText.trim();
        }

        return eventText
            .split(/\r?\n/)
            .filter(line => line.startsWith('data:'))
            .map(line => line.substring(5).trimStart())
            .join('\n')
            .trim();
    }

    function processEvent(rawEvent) {
        const payload = extractSsePayload(rawEvent);
        if (!payload) {
            return null;
        }

        try {
            const data = JSON.parse(payload);

            if (data.type === 'content') {
                fullText = data.full_text || `${fullText}${data.content || ''}`;
                chunkCount += 1;
                renderStreamingStatus();
                return null;
            }

            if (data.type === 'status') {
                if (streamingStatus) {
                    const message = data.message || '正在整理 AI 结果...';
                    streamingStatus.innerHTML = `
                        <div style="margin-bottom:8px;">${message}</div>
                        <div style="font-size:0.82rem; color:var(--theme-accent, #93c5fd);">已接收 ${chunkCount} 段内容，连接仍在进行中。</div>
                    `;
                }
                return null;
            }

            if (data.type === 'done') {
                finalResult = data;

                if (data.normal && data.normal.length > 0) {
                    const numbers = [...data.normal];
                    if (data.special && data.special.number) {
                        numbers.push(data.special.number);
                    }

                    const selectedRegion = document.querySelector('.region-btn.active').dataset.region;
                    // 生肖映射按当前年份规则取值。
                    const selectedYear = new Date().getFullYear();

                    return fetch(`/api/get_zodiacs?numbers=${numbers.join(',')}&region=${selectedRegion}&year=${selectedYear}`)
                        .then(response => {
                            if (!response.ok) {
                                throw new Error(`获取生肖数据失败: ${response.status}`);
                            }
                            return response.json();
                        })
                        .then(zodiacData => {
                            finalResult.normal_zodiacs = zodiacData.normal_zodiacs;
                            if (finalResult.special) {
                                finalResult.special.sno_zodiac = zodiacData.special_zodiac;
                            }
                        })
                        .catch(error => {
                            console.error('获取生肖数据失败:', error);
                        })
                        .then(() => {
                            if (!finalResult.saved) {
                                savePredictionRecord(finalResult);
                            }
                        });
                }

                if (!finalResult.saved) {
                    savePredictionRecord(finalResult);
                }
                return null;
            }

            if (data.type === 'error') {
                document.getElementById('predictionIndicator').style.display = 'none';
                streamingText.innerHTML = `
                    <div style="background: rgba(220, 53, 69, 0.1); padding: 15px; border-radius: 10px; text-align: center; color: #dc3545;">
                        <i class="fas fa-exclamation-circle" style="font-size: 2rem; margin-bottom: 10px;"></i>
                        <p>${data.error}</p>
                    </div>
                `;
            }
        } catch (e) {
            console.error('解析SSE事件失败:', e, 'Payload:', payload);
        }

        return null;
    }

    function read() {
        return reader.read().then(({ done, value }) => {
            if (done) {
                if (buffer.trim()) {
                    processEvent(buffer);
                    buffer = '';
                }
                // 流式传输完成，隐藏加载指示器
                document.getElementById('predictionIndicator').style.display = 'none';

                // 如果有最终结果，显示号码
                if (finalResult) {
                    displayFinalResult(finalResult, strategy);
                }
                return;
            }

            buffer += decoder.decode(value, { stream: true });
            const normalizedBuffer = buffer.replace(/\r\n/g, '\n');
            const events = normalizedBuffer.split('\n\n');
            buffer = events.pop() || '';

            for (const eventText of events) {
                if (!eventText.trim()) continue;
                const pending = processEvent(eventText);
                if (pending) {
                    return pending.then(() => read());
                }
            }

            return read();
        }).catch(error => {
            document.getElementById('predictionIndicator').style.display = 'none';
            console.error('流式预测连接中断:', error);

            if (finalResult) {
                displayFinalResult(finalResult, strategy);
                return;
            }

            if (streamingText) {
                streamingText.innerHTML = `
                    <div style="background: rgba(220, 53, 69, 0.1); padding: 15px; border-radius: 10px; text-align: center; color: #dc3545;">
                        <i class="fas fa-exclamation-circle" style="font-size: 2rem; margin-bottom: 10px;"></i>
                        <p>AI 预测连接中断，请重试一次。</p>
                    </div>
                `;
            }
        });
    }

    return read();
}

function savePredictionRecord(data) {
    if (!data || !data.period || !data.normal || !data.special || !data.special.number) {
        return;
    }

    const payload = {
        region: data.region || document.querySelector('.region-btn.active')?.dataset.region,
        period: data.period,
        strategy: data.strategy || 'ai',
        normal_numbers: data.normal,
        special_number: data.special.number,
        special_zodiac: data.special.sno_zodiac || '',
        model_meta: data.model_meta || {},
        prediction_text: data.recommendation_text || ''
    };

    if (!payload.region) {
        return;
    }

    fetch('/user/save-prediction', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'same-origin',
        body: JSON.stringify(payload)
    }).catch(() => {});
}

function shouldShowNormalNumbers() {
    return Boolean(window.userPredictionSettings && window.userPredictionSettings.showNormalNumbers);
}

function getStrategyLabel(strategy) {
    const labels = {
        hot: '热门预测',
        cold: '冷门预测',
        trend: '走势预测',
        hybrid: '综合预测',
        balanced: '均衡预测',
        ml: '机器学习预测',
        markov: '马尔科夫预测',
        ai: 'AI智能预测',
    };
    return labels[strategy] || strategy || '未知';
}

function getMlRuntimeProfileLabel(value) {
    const labels = {
        base: '标准模式',
        compact: '轻量模式',
        deep: '深度模式',
        adaptive: '自动调整',
        recent_bias: '更看近期走势',
        context_bias: '更看号码属性',
        recency_trim: '少看复杂走势',
        regularized: '更稳一点',
        blend_search: '多种算法混合试算',
        learned_feature_bias: '按近期学习结果微调',
    };
    return labels[value] || value || '标准模式';
}

function getMlFeatureProfileLabel(value) {
    const labels = {
        full: '综合参考全部因素',
        compact_structure: '少看整体结构',
        compact_attributes: '少看波色生肖单双',
        compact_recency: '少看近期走势',
    };
    return labels[value] || value || '综合参考全部因素';
}

function getMlPromotionStrengthLabel(value) {
    const labels = {
        hold: '继续观察',
        watch: '重点观察',
        promoted: '已作为常用设置',
    };
    return labels[value] || value || '观察中';
}

function formatMlRuntimeSearchWindow(item) {
    const historyWindow = Number(item?.history_window || 0);
    const featureWindow = Number(item?.feature_window || 0);
    const parts = [];
    if (historyWindow > 0) {
        parts.push(`回看${historyWindow}期`);
    }
    if (featureWindow > 0) {
        parts.push(`取近${featureWindow}期特征`);
    }
    const featureProfile = item?.feature_profile || 'full';
    parts.push(getMlFeatureProfileLabel(featureProfile));
    return parts.join(' · ');
}

function renderPredictionInsights(data, strategy) {
    const sections = [];

    if (strategy === 'ml' && data.model_meta) {
        const meta = data.model_meta;
        const displayCopy = meta.display_copy || {};
        const runtimeSearch = Array.isArray(meta.runtime_search) ? meta.runtime_search : [];
        const searchRows = runtimeSearch.length
            ? runtimeSearch.map(item => `
                <div style="display:grid; grid-template-columns: 1.1fr 0.8fr 0.8fr 0.8fr; gap:8px; font-size:0.82rem; padding:6px 0; border-top:1px dashed rgba(0,0,0,0.08);">
                    <div>${getMlRuntimeProfileLabel(item.profile)}</div>
                    <div>${item.top1_hit_rate}%</div>
                    <div>${item.top6_hit_rate}%</div>
                    <div>${formatMlRuntimeSearchWindow(item)}</div>
                </div>
            `).join('')
            : '<div style="font-size:0.82rem; color:var(--theme-text, #dbe4f0);">样本还少，先按基础方式来算。</div>';

        const specialVotes = meta.ensemble_special_votes || {};
        const voteEntries = Object.entries(specialVotes)
            .sort((a, b) => Number(b[1]) - Number(a[1]) || Number(a[0]) - Number(b[0]))
            .slice(0, 5)
            .map(([num, votes]) => `${num}(${Number(votes).toFixed(2).replace(/\.00$/, '')})`)
            .join('、');
        const ensembleWeights = meta.ensemble_strategy_weights || {};
        const weightEntries = Object.entries(ensembleWeights)
            .sort((a, b) => Number(b[1]) - Number(a[1]))
            .map(([key, value]) => `${getStrategyLabel(key)}:${Number(value).toFixed(1).replace(/\.0$/, '')}%`)
            .join('、');
        const weightReasonRows = Array.isArray(displayCopy.weight_reason_items)
            ? displayCopy.weight_reason_items.map((item, index) => {
                const accentPalette = [
                    { bg: 'linear-gradient(135deg, rgba(255,248,214,0.96), rgba(255,236,176,0.92))', border: 'rgba(196, 146, 0, 0.28)', badgeBg: '#c69200', badgeColor: '#fffaf0', title: '#7a5600', ribbonBg: 'linear-gradient(90deg, rgba(198,146,0,0.96), rgba(255,193,7,0.92))', ribbonTitle: '最常参考', ribbonNote: '这次参考力度最高' },
                    { bg: 'linear-gradient(135deg, rgba(240,244,248,0.96), rgba(223,231,239,0.92))', border: 'rgba(96, 125, 139, 0.26)', badgeBg: '#607d8b', badgeColor: '#f8fbff', title: '#38505d', ribbonBg: 'linear-gradient(90deg, rgba(96,125,139,0.96), rgba(176,190,197,0.92))', ribbonTitle: '次常参考', ribbonNote: '这次参考力度第二' },
                    { bg: 'linear-gradient(135deg, rgba(255,241,230,0.96), rgba(251,223,198,0.92))', border: 'rgba(191, 102, 34, 0.22)', badgeBg: '#bf6622', badgeColor: '#fff7f1', title: '#8a4516', ribbonBg: 'linear-gradient(90deg, rgba(191,102,34,0.96), rgba(205,127,50,0.92))', ribbonTitle: '辅助参考', ribbonNote: '这次作为补充参考' },
                ][Math.min(index, 2)];
                const rankLabel = `#${item.rank || index + 1}`;
                const rankRibbon = `<div style="display:flex; align-items:center; justify-content:space-between; gap:12px; margin:-10px -12px 10px; padding:8px 12px; border-radius:10px 10px 0 0; background: ${accentPalette.ribbonBg}; color:#fffaf0; box-shadow: inset 0 -1px 0 rgba(255,255,255,0.18);"><span style="font-size:0.78rem; font-weight:900; letter-spacing:0.04em;">${item.ribbon_title || accentPalette.ribbonTitle}</span><span style="font-size:0.76rem; font-weight:700;">${item.ribbon_note || accentPalette.ribbonNote}</span></div>`;
                const cardShadow = index === 0
                    ? '0 10px 22px rgba(198, 146, 0, 0.16)'
                    : index === 1
                        ? '0 8px 18px rgba(96, 125, 139, 0.12)'
                        : '0 8px 18px rgba(191, 102, 34, 0.10)';
                const cardScale = index === 0 ? 'transform: translateY(-1px);' : '';
                return `
                    <div style="min-width:0; padding:10px 12px; border-radius:10px; background: ${accentPalette.bg}; border:1px solid ${accentPalette.border}; box-shadow: ${cardShadow}; ${cardScale}">
                        ${rankRibbon}
                        <div style="display:flex; align-items:center; justify-content:space-between; gap:10px;">
                            <div style="display:flex; align-items:center; gap:8px;">
                                <span style="display:inline-flex; align-items:center; justify-content:center; min-width:34px; height:22px; padding:0 8px; border-radius:999px; background:${accentPalette.badgeBg}; color:${accentPalette.badgeColor}; font-size:0.78rem; font-weight:800;">${rankLabel}</span>
                                <span style="font-weight:800; color:${accentPalette.title};">${item.strategy_label || ''}</span>
                            </div>
                            <span style="font-size:0.82rem; font-weight:800; color:${accentPalette.title};">${item.weight_text || ''}</span>
                        </div>
                        <div style="margin-top:4px; font-size:0.8rem; color:#46655f;">${item.accuracy_text || ''}</div>
                        ${item.window_accuracy_text ? `<div style="margin-top:4px; font-size:0.78rem; color:#5e7a73;">${item.window_accuracy_text}</div>` : ''}
                        <div style="margin-top:4px; font-size:0.8rem; color:#46655f;">${item.multiplier_text || ''}</div>
                    </div>
                `;
            }).join('')
            : '';
        const metricItems = [
            ['一码命中过', `${meta.top1_hit_rate ?? 0}%`],
            ['六码命中过', `${meta.top6_hit_rate ?? 0}%`],
            ['本期参考分', `${meta.special_probability ?? 0}%`],
            ['参考样本', `${meta.evaluation_draws ?? meta.draw_samples ?? 0}期`],
            ['本次偏向', getMlRuntimeProfileLabel(meta.runtime_profile)],
            ['综合分', meta.runtime_score ?? 0],
            ['本次取舍', getMlFeatureProfileLabel(meta.feature_profile)],
            ['学习状态', getMlPromotionStrengthLabel(meta.promotion_strength)],
        ];
        const metricCards = metricItems.map(([label, value]) => `
            <div style="min-width:0; padding:10px 12px; border-radius:8px; background:var(--theme-surface-soft, rgba(30, 41, 59, 0.62)); border:1px solid var(--theme-border, rgba(148, 163, 184, 0.14));">
                <div style="font-size:0.72rem; color:var(--theme-text-muted, #91a4bd); font-weight:700;">${label}</div>
                <div style="margin-top:4px; font-size:0.96rem; line-height:1.25; color:var(--theme-text-strong, #f8fafc); font-weight:850; overflow-wrap:anywhere;">${value}</div>
            </div>
        `).join('');
        const detailItems = [
            displayCopy.primary_config,
            displayCopy.preferred_features,
            displayCopy.preferred_runtimes,
            displayCopy.color_preference,
            displayCopy.parity_preference,
            displayCopy.six_reference,
            displayCopy.final_selection_backtest,
            displayCopy.special_selection_reason,
            displayCopy.selected_strategies,
            displayCopy.weight_summary,
        ].filter(Boolean);
        const detailRows = detailItems.map(text => `
            <div style="display:flex; align-items:flex-start; gap:8px; min-width:0; color:var(--theme-text, #cbd5e1); font-size:0.82rem; line-height:1.65;">
                <span style="width:5px; height:5px; flex:0 0 auto; margin-top:0.62em; border-radius:999px; background:#38bdf8;"></span>
                <span style="min-width:0; overflow-wrap:anywhere;">${text}</span>
            </div>
        `).join('');
        const specialVotesRow = displayCopy.special_votes
            ? `<div style="margin-top:10px; padding:9px 11px; border-radius:8px; background:rgba(14, 165, 233, 0.10); border:1px solid rgba(56, 189, 248, 0.18); color:var(--theme-text, #dbeafe); font-size:0.82rem; line-height:1.55;">${displayCopy.special_votes}</div>`
            : '';

        sections.push(`
            <div style="margin-top: 18px; display:grid; gap:12px;">
                <div style="padding: 16px; border-radius: 12px; background: var(--theme-surface, rgba(15, 23, 42, 0.9)); border: 1px solid rgba(45, 212, 191, 0.18); text-align:left;">
                    <div style="display:flex; align-items:center; justify-content:space-between; gap:12px; margin-bottom:12px;">
                        <div style="font-size: 0.96rem; font-weight: 850; color: var(--theme-text-strong, #f8fafc);">机器学习说明</div>
                        <div style="font-size:0.74rem; color:var(--theme-accent, #93c5fd); font-weight:750;">本期系统试算结果</div>
                    </div>
                    <div style="display:grid; grid-template-columns: repeat(auto-fit, minmax(132px, 1fr)); gap:8px;">${metricCards}</div>
                    ${detailRows ? `<div style="margin-top:12px; display:grid; grid-template-columns:repeat(auto-fit, minmax(280px, 1fr)); gap:4px 18px;">${detailRows}</div>` : ''}
                    ${weightReasonRows ? `<div style="margin-top:14px; padding-top:12px; border-top:1px solid rgba(148, 163, 184, 0.14);"><div style="display:flex; align-items:flex-end; justify-content:space-between; gap:12px; color:var(--theme-text-strong, #f8fafc);"><strong style="font-size:0.86rem;">策略参考来源</strong>${displayCopy.weight_reason_summary ? `<span style="font-size:0.76rem; color:var(--theme-text-muted, #9fb1c8);">${displayCopy.weight_reason_summary}</span>` : ''}</div><div style="margin-top:9px; display:grid; grid-template-columns:repeat(auto-fit, minmax(220px, 1fr)); gap:10px;">${weightReasonRows}</div></div>` : ''}
                    ${specialVotesRow}
                </div>
                <div style="padding: 14px; border-radius: 12px; background: var(--theme-surface, rgba(15, 23, 42, 0.88)); border: 1px solid rgba(96, 165, 250, 0.18);">
                    <div style="font-size: 0.92rem; font-weight: 700; color: var(--theme-text-strong, #f8fafc); margin-bottom: 8px;">系统试算记录</div>
                    <div style="display:grid; grid-template-columns: 1.1fr 0.8fr 0.8fr 0.8fr; gap:8px; font-size:0.78rem; color:var(--theme-text, #dbe4f0); font-weight:700; padding-bottom:6px;">
                        <div>偏向</div>
                        <div>一码</div>
                        <div>六码命中</div>
                        <div>试算范围</div>
                    </div>
                    ${searchRows}
                </div>
            </div>
        `);
    }

    return sections.join('');
}

// 显示最终结果（包括号码）
function displayFinalResult(data, strategy) {
    const predictionContent = document.getElementById('predictionContent');
    const displayCopy = data.display_copy || {};
    const strategyTitle = displayCopy.strategy_title || getStrategyLabel(strategy);
    const strategyIcon = displayCopy.strategy_icon || 'robot';
    const specialNumberTitle = displayCopy.special_number_title || '特码';
    const analysisTitle = displayCopy.analysis_title || 'AI分析';

    // 创建预测结果HTML
    let html = `
        <div style="text-align: center; margin-bottom: 20px;">
            <span style="background: rgba(0, 123, 255, 0.1); color: #007bff; padding: 5px 15px; border-radius: 20px; font-weight: 600;">
                <i class="fas fa-${strategyIcon}"></i> ${strategyTitle}
            </span>
        </div>
    `;

    const showReferenceNumbers = shouldShowNormalNumbers();

    // 显示平码/六码参考
    if (showReferenceNumbers && data.normal && data.normal.length > 0) {
        html += '<div style="display: flex; justify-content: center; flex-wrap: wrap; gap: 15px; margin-bottom: 20px;">';

        // 获取生肖数据
        const zodiacs = data.normal_zodiacs || [];

        data.normal.forEach((num, index) => {
            const colorClass = getBallColorClass(num);
            const zodiac = zodiacs[index] || '';

            html += `
                <div style="display: flex; flex-direction: column; align-items: center;">
                    <div class="lottery-ball ${colorClass}" style="margin-bottom: 5px;">${num}</div>
                    <div style="font-size: 0.9rem; font-weight: 600; color: var(--theme-text-strong, #f8fafc);">${zodiac}</div>
                </div>
            `;
        });

        html += '</div>';
    }

    // 显示特码
    if (data.special && data.special.number) {
        const specialNum = data.special.number;
        const colorClass = getBallColorClass(specialNum);
        const zodiac = data.special.sno_zodiac || '';

        html += `
            <div style="display: flex; align-items: center; justify-content: center; margin-top: 20px; position: relative;">
                <div style="font-size: 1.2rem; font-weight: 700; color: var(--theme-text-strong, #f8fafc); margin-right: 15px;">${specialNumberTitle}:</div>
                <div style="position: relative; display: flex; flex-direction: column; align-items: center;">
                    <div style="position: absolute; width: 70px; height: 70px; border-radius: 50%; background: radial-gradient(circle, rgba(255,215,0,0.4) 0%, rgba(255,215,0,0) 70%); z-index: 0; top: 20px; left: 50%; transform: translate(-50%, -50%);"></div>
                    <div class="lottery-ball ${colorClass} special" style="width: 50px; height: 50px; font-size: 1.4rem; border: 3px solid #ffd700; margin-bottom: 5px; position: relative; z-index: 1; box-shadow: 0 2px 15px rgba(0, 0, 0, 0.3);">${specialNum}</div>
                    <div style="font-size: 1rem; font-weight: 600; color: var(--theme-text-strong, #f8fafc);">${zodiac}</div>
                </div>
            </div>
        `;
    }

    // 显示AI分析文本
    if (data.recommendation_text) {
        data.recommendation_text = sanitizeAiRecommendationText(data.recommendation_text);
        ensureMarkdownTools(renderMarkdown);

        function renderMarkdown() {
            const parsedContent = renderSafeMarkdown(data.recommendation_text);

            html += `
                <div style="margin-top: 20px; text-align: left; background: var(--theme-surface, rgba(15, 23, 42, 0.88)); color: var(--theme-text-strong, #f8fafc); padding: 15px; border-radius: 10px; border: 1px solid var(--theme-border, rgba(148, 163, 184, 0.14));">
                    <h4 style="margin-bottom: 10px; color: var(--theme-text-strong, #f8fafc);">${analysisTitle}:</h4>
                    <div style="line-height: 1.6; color: var(--theme-text, #dbe4f0);" class="markdown-content">${parsedContent}</div>
                </div>
            `;

            predictionContent.innerHTML = html;

            // 添加Markdown样式
            const style = document.createElement('style');
            style.textContent = `
                .markdown-content h1, .markdown-content h2, .markdown-content h3,
                .markdown-content h4, .markdown-content h5, .markdown-content h6 {
                    margin-top: 1em;
                    margin-bottom: 0.5em;
                    font-weight: 600;
                    color: var(--theme-text-strong, #f8fafc);
                }
                .markdown-content h1 { font-size: 1.8em; }
                .markdown-content h2 { font-size: 1.6em; }
                .markdown-content h3 { font-size: 1.4em; }
                .markdown-content h4 { font-size: 1.2em; }
                .markdown-content h5 { font-size: 1.1em; }
                .markdown-content h6 { font-size: 1em; }
                .markdown-content p { margin-bottom: 1em; color: var(--theme-text, #dbe4f0); }
                .markdown-content strong { font-weight: 700; }
                .markdown-content em { font-style: italic; }
                .markdown-content ul, .markdown-content ol {
                    margin-left: 2em;
                    margin-bottom: 1em;
                }
                .markdown-content li { margin-bottom: 0.5em; }
                .markdown-content code {
                    background-color: var(--theme-surface-soft, rgba(30,41,59,0.9));
                    padding: 0.2em 0.4em;
                    border-radius: 3px;
                    font-family: monospace;
                }
                .markdown-content pre {
                    background-color: var(--theme-surface, rgba(15,23,42,0.9));
                    padding: 1em;
                    border-radius: 5px;
                    overflow-x: auto;
                    margin-bottom: 1em;
                }
                .markdown-content pre code {
                    background-color: transparent;
                    padding: 0;
                }
                .markdown-content blockquote {
                    border-left: 4px solid rgba(148,163,184,0.3);
                    padding-left: 1em;
                    margin-left: 0;
                    color: var(--theme-text, #dbe4f0);
                }
                .markdown-content table {
                    border-collapse: collapse;
                    width: 100%;
                    margin-bottom: 1em;
                }
                .markdown-content table th, .markdown-content table td {
                    border: 1px solid rgba(148,163,184,0.18);
                    padding: 8px;
                    text-align: left;
                }
                .markdown-content table th {
                    background-color: var(--theme-surface-soft, rgba(30,41,59,0.9));
                }
            `;
            document.head.appendChild(style);
        }

        return; // 提前返回，因为renderMarkdown会设置innerHTML
    }

    predictionContent.innerHTML = html;
}

// 显示预测结果
function displayPrediction(data, strategy) {
    const predictionResult = document.getElementById('predictionResult');
    predictionResult.style.display = 'flex';
    
    const predictionContent = document.getElementById('predictionContent');
    
    // 检查是否有错误
    if (data.error) {
        predictionContent.innerHTML = `
            <div style="background: rgba(220, 53, 69, 0.1); padding: 15px; border-radius: 10px; text-align: center; color: #dc3545;">
                <i class="fas fa-exclamation-circle" style="font-size: 2rem; margin-bottom: 10px;"></i>
                <p>${data.error}</p>
            </div>
        `;
        return;
    }
    
    // 创建预测结果HTML
    let html = '';
    
    // 根据策略显示不同的标题
    const displayCopy = data.display_copy || {};
    const strategyTitle = displayCopy.strategy_title || getStrategyLabel(strategy);
    const strategyIcon = displayCopy.strategy_icon || 'dice';
    const specialNumberTitle = displayCopy.special_number_title || '特码';
    const analysisTitle = displayCopy.analysis_title || '分析说明';
    
    html += `<div style="text-align: center; margin-bottom: 20px;">
        <span style="background: rgba(0, 123, 255, 0.1); color: #007bff; padding: 5px 15px; border-radius: 20px; font-weight: 600;">
            <i class="fas fa-${strategyIcon}"></i> ${strategyTitle}
        </span>
    </div>`;
    
    const showReferenceNumbers = shouldShowNormalNumbers();

    // 显示平码/六码参考
    if (showReferenceNumbers && data.normal && data.normal.length > 0) {
        html += '<div style="display: flex; justify-content: center; flex-wrap: wrap; gap: 15px; margin-bottom: 20px;">';
        
        // 获取生肖数据
        const zodiacs = data.normal_zodiacs || [];
        
        data.normal.forEach((num, index) => {
            const colorClass = getBallColorClass(num);
            const zodiac = zodiacs[index] || '';
            
            html += `
                <div style="display: flex; flex-direction: column; align-items: center;">
                    <div class="lottery-ball ${colorClass}" style="margin-bottom: 5px;">${num}</div>
                    <div style="font-size: 0.9rem; font-weight: 600; color: var(--theme-text-strong, #f8fafc);">${zodiac}</div>
                </div>
            `;
        });
        
        html += '</div>';
    }
    
    // 显示特码
    if (data.special && data.special.number) {
        const specialNum = data.special.number;
        const colorClass = getBallColorClass(specialNum);
        const zodiac = data.special.sno_zodiac || '';
        
        html += `
            <div style="display: flex; align-items: center; justify-content: center; margin-top: 20px; position: relative;">
                <div style="font-size: 1.2rem; font-weight: 700; color: var(--theme-text-strong, #f8fafc); margin-right: 15px;">${specialNumberTitle}:</div>
                <div style="position: relative; display: flex; flex-direction: column; align-items: center;">
                    <div style="position: absolute; width: 70px; height: 70px; border-radius: 50%; background: radial-gradient(circle, rgba(255,215,0,0.4) 0%, rgba(255,215,0,0) 70%); z-index: 0; top: 20px; left: 50%; transform: translate(-50%, -50%);"></div>
                    <div class="lottery-ball ${colorClass} special" style="width: 50px; height: 50px; font-size: 1.4rem; border: 3px solid #ffd700; margin-bottom: 5px; position: relative; z-index: 1; box-shadow: 0 2px 15px rgba(0, 0, 0, 0.3);">${specialNum}</div>
                    <div style="font-size: 1rem; font-weight: 600; color: var(--theme-text-strong, #f8fafc);">${zodiac}</div>
                </div>
            </div>
        `;
    }

    const insightsHtml = renderPredictionInsights(data, strategy);
    if (insightsHtml) {
        html += insightsHtml;
    }
    
    // 显示AI分析文本
    if (data.recommendation_text) {
        data.recommendation_text = sanitizeAiRecommendationText(data.recommendation_text);
        ensureMarkdownTools(renderMarkdown);
        
        function renderMarkdown() {
            const parsedContent = renderSafeMarkdown(data.recommendation_text);
            
            html += `
                <div style="margin-top: 20px; text-align: left; background: var(--theme-surface, rgba(15, 23, 42, 0.88)); color: var(--theme-text-strong, #f8fafc); padding: 15px; border-radius: 10px; border: 1px solid var(--theme-border, rgba(148, 163, 184, 0.14));">
                    <h4 style="margin-bottom: 10px; color: var(--theme-text-strong, #f8fafc);">${analysisTitle}:</h4>
                    <div style="line-height: 1.6; color: var(--theme-text, #dbe4f0);" class="markdown-content">${parsedContent}</div>
                </div>
            `;
            
            predictionContent.innerHTML = html;
            
            // 添加Markdown样式
            const style = document.createElement('style');
            style.textContent = `
                .markdown-content h1, .markdown-content h2, .markdown-content h3, 
                .markdown-content h4, .markdown-content h5, .markdown-content h6 {
                    margin-top: 1em;
                    margin-bottom: 0.5em;
                    font-weight: 600;
                    color: var(--theme-text-strong, #f8fafc);
                }
                .markdown-content h1 { font-size: 1.8em; }
                .markdown-content h2 { font-size: 1.6em; }
                .markdown-content h3 { font-size: 1.4em; }
                .markdown-content h4 { font-size: 1.2em; }
                .markdown-content h5 { font-size: 1.1em; }
                .markdown-content h6 { font-size: 1em; }
                .markdown-content p { margin-bottom: 1em; color: var(--theme-text, #dbe4f0); }
                .markdown-content strong { font-weight: 700; }
                .markdown-content em { font-style: italic; }
                .markdown-content ul, .markdown-content ol { 
                    margin-left: 2em; 
                    margin-bottom: 1em;
                }
                .markdown-content li { margin-bottom: 0.5em; }
                .markdown-content code {
                    background-color: var(--theme-surface-soft, rgba(30,41,59,0.9));
                    padding: 0.2em 0.4em;
                    border-radius: 3px;
                    font-family: monospace;
                }
                .markdown-content pre {
                    background-color: var(--theme-surface, rgba(15,23,42,0.9));
                    padding: 1em;
                    border-radius: 5px;
                    overflow-x: auto;
                    margin-bottom: 1em;
                }
                .markdown-content pre code {
                    background-color: transparent;
                    padding: 0;
                }
                .markdown-content blockquote {
                    border-left: 4px solid rgba(148,163,184,0.3);
                    padding-left: 1em;
                    margin-left: 0;
                    color: var(--theme-text, #dbe4f0);
                }
                .markdown-content table {
                    border-collapse: collapse;
                    width: 100%;
                    margin-bottom: 1em;
                }
                .markdown-content table th, .markdown-content table td {
                    border: 1px solid rgba(148,163,184,0.18);
                    padding: 8px;
                    text-align: left;
                }
                .markdown-content table th {
                    background-color: var(--theme-surface-soft, rgba(30,41,59,0.9));
                }
            `;
            document.head.appendChild(style);
        }
        
        return; // 提前返回，因为renderMarkdown会设置innerHTML
    }
    
    predictionContent.innerHTML = html;
}

// 清除预测结果
function clearPredictionResult() {
    const predictionResult = document.getElementById('predictionResult');
    if (predictionResult) {
        predictionResult.style.display = 'none';
    }
    
    const predictionContent = document.getElementById('predictionContent');
    if (predictionContent) {
        predictionContent.innerHTML = '';
    }
}

// 五码五肖按钮仅在澳门地区显示
function updateMacauFiveZodiacVisibility() {
    const button = document.getElementById('macauFiveZodiacBtn');
    if (!button) return;
    const region = document.querySelector('.region-btn.active')?.dataset.region || 'macau';
    button.style.display = region === 'macau' ? '' : 'none';
}

// 获取澳门采集的五码五肖（只展示，不写入预测记录）
function getMacauFiveZodiac() {
    const indicator = document.getElementById('predictionIndicator');
    const titleEl = indicator ? indicator.querySelector('p:first-child') : null;
    const subEl = indicator ? indicator.querySelector('p:last-child') : null;
    const origTitle = titleEl ? titleEl.textContent : '';
    const origSub = subEl ? subEl.textContent : '';

    if (indicator) {
        if (titleEl) titleEl.textContent = '正在获取五码五肖';
        if (subEl) subEl.textContent = '若尚未采集将自动采集，请稍候...';
        indicator.style.display = 'block';
    }

    const restoreIndicator = () => {
        if (indicator) {
            indicator.style.display = 'none';
            if (titleEl && origTitle) titleEl.textContent = origTitle;
            if (subEl && origSub) subEl.textContent = origSub;
        }
    };

    fetch('/api/macau_five_zodiac')
        .then(response => response.json()
            .catch(() => ({}))
            .then(data => {
                if (!response.ok || data.error) {
                    throw new Error(data.error || `HTTP错误! 状态: ${response.status}`);
                }
                return data;
            }))
        .then(data => {
            restoreIndicator();
            displayMacauFiveZodiac(data);
        })
        .catch(error => {
            restoreIndicator();
            console.error('获取五码五肖失败:', error);
            const predictionResult = document.getElementById('predictionResult');
            const predictionContent = document.getElementById('predictionContent');
            if (!predictionResult || !predictionContent) return;
            predictionResult.style.display = 'flex';
            predictionContent.innerHTML = `
                <div style="background: rgba(220, 53, 69, 0.1); padding: 15px; border-radius: 10px; text-align: center; color: #dc3545;">
                    <i class="fas fa-exclamation-circle" style="font-size: 2rem; margin-bottom: 10px;"></i>
                    <p>获取五码五肖失败: ${error.message}</p>
                </div>
            `;
        });
}

// 五码五肖命中结果配色（与「澳门采集」统计页保持一致）
const FIVE_ZODIAC_HIT_STYLES = {
    any_hit: { color: 'var(--theme-green-text, #86efac)', background: 'rgba(22, 163, 74, 0.18)' },
    number_hit: { color: 'var(--theme-green-text, #86efac)', background: 'rgba(22, 163, 74, 0.18)' },
    zodiac_hit: { color: 'var(--theme-sky-text, #93c5fd)', background: 'rgba(37, 99, 235, 0.18)' },
    wrong: { color: 'var(--theme-red-text, #fca5a5)', background: 'rgba(220, 38, 38, 0.18)' },
};

// 「五码五肖」与「最近一期命中」并排两栏，窄屏自动换行堆叠
const FIVE_ZODIAC_ROW_STYLE = 'display: flex; flex-wrap: wrap; align-items: stretch; gap: 12px;';
const FIVE_ZODIAC_COLUMN_STYLE = 'flex: 1 1 210px; min-width: 0; padding: 12px; border-radius: 12px; background: var(--theme-surface, rgba(15, 23, 42, 0.6)); border: 1px solid var(--theme-border-strong, rgba(148, 163, 184, 0.18));';
const FIVE_ZODIAC_COLUMN_TITLE_STYLE = 'text-align: center; color: var(--theme-text-strong, #f8fafc); font-weight: 700; font-size: 0.9rem;';
const FIVE_ZODIAC_COLUMN_META_STYLE = 'margin-top: 6px; display: flex; align-items: center; justify-content: center; flex-wrap: wrap; gap: 8px;';
const FIVE_ZODIAC_GROUP_LABEL_STYLE = 'text-align: center; margin-bottom: 6px; color: var(--theme-text, #cbd5e1); font-size: 0.8rem; font-weight: 700;';

// 命中的号码用金色光圈标出
function fiveZodiacBallHtml(number, hitNumber) {
    const isHit = hitNumber && String(number) === String(hitNumber);
    const ringStyle = isHit ? ' outline: 3px solid #facc15; outline-offset: 2px;' : '';
    return `<div class="lottery-ball ${getBallColorClass(number)}" style="width: 30px; height: 30px; font-size: 0.82rem; margin: 0;${ringStyle}">${number}</div>`;
}

// 命中的生肖用金色标签标出
function fiveZodiacChipHtml(zodiac, hitZodiac) {
    const isHit = hitZodiac && String(zodiac) === String(hitZodiac);
    const style = isHit
        ? 'background: rgba(250, 204, 21, 0.2); color: var(--theme-gold-text, #fde68a); border: 1px solid rgba(250, 204, 21, 0.7);'
        : 'background: rgba(59, 130, 246, 0.15); color: var(--theme-text, #dbeafe); border: 1px solid rgba(96, 165, 250, 0.35);';
    return `<span style="${style} border-radius: 999px; padding: 4px 9px; font-size: 0.8rem; font-weight: 700;">${zodiac}</span>`;
}

function fiveZodiacResultPillHtml(hit) {
    const style = FIVE_ZODIAC_HIT_STYLES[hit.result_key] || FIVE_ZODIAC_HIT_STYLES.wrong;
    return `<span style="padding: 3px 12px; border-radius: 999px; font-size: 0.78rem; font-weight: 700; color: ${style.color}; background: ${style.background};">${hit.result_label}</span>`;
}

// 一栏内的「五码 + 五肖」
function fiveZodiacPicksHtml(numbers, zodiacs, hitNumber, hitZodiac) {
    let html = '';
    if (numbers.length > 0) {
        html += `<div style="${FIVE_ZODIAC_GROUP_LABEL_STYLE}">五码</div>`;
        html += '<div style="display: flex; flex-wrap: wrap; justify-content: center; gap: 7px; margin-bottom: 10px;">';
        numbers.forEach(num => { html += fiveZodiacBallHtml(num, hitNumber); });
        html += '</div>';
    }
    if (zodiacs.length > 0) {
        html += `<div style="${FIVE_ZODIAC_GROUP_LABEL_STYLE}">五肖</div>`;
        html += '<div style="display: flex; flex-wrap: wrap; justify-content: center; gap: 6px;">';
        zodiacs.forEach(zodiac => { html += fiveZodiacChipHtml(zodiac, hitZodiac); });
        html += '</div>';
    }
    return html;
}

// 开奖特码 + 生肖 + 日期
function fiveZodiacDrawResultHtml(hit) {
    const special = String(hit.special_number || '').trim();
    const zodiac = String(hit.special_zodiac || '').trim();
    const drawDate = String(hit.draw_date || '').trim();
    return `
        <div style="display: flex; align-items: center; justify-content: center; flex-wrap: wrap; gap: 8px;">
            <span style="color: var(--theme-text-muted, #94a3b8); font-size: 0.8rem;">开奖特码</span>
            <div class="lottery-ball special ${getBallColorClass(special)}" style="width: 34px; height: 34px; font-size: 0.85rem; margin: 0;">${special || '-'}</div>
            ${zodiac ? `<span style="color: var(--theme-gold-text, #fde68a); font-weight: 700; font-size: 0.85rem;">${zodiac}</span>` : ''}
            ${drawDate ? `<span style="color: var(--theme-text-muted, #94a3b8); font-size: 0.75rem;">${drawDate}</span>` : ''}
        </div>
    `;
}

// 展示澳门采集的五码五肖
function displayMacauFiveZodiac(data) {
    const predictionResult = document.getElementById('predictionResult');
    const predictionContent = document.getElementById('predictionContent');
    if (!predictionResult || !predictionContent) return;

    predictionResult.style.display = 'flex';

    const numbers = Array.isArray(data.numbers) ? data.numbers : [];
    const zodiacs = Array.isArray(data.zodiacs) ? data.zodiacs : [];
    const period = data.period ? String(data.period) : '';
    const hit = data.hit && typeof data.hit === 'object' ? data.hit : null;
    const currentHit = hit && hit.is_current ? hit : null;
    const currentHitNumber = currentHit ? String(currentHit.special_number || '').trim() : '';
    const currentHitZodiac = currentHit ? String(currentHit.special_zodiac || '').trim() : '';

    let html = `
        <div style="text-align: center; margin-bottom: 14px;">
            <span style="background: rgba(255, 193, 7, 0.14); color: var(--theme-gold-text, #fbbf24); padding: 5px 15px; border-radius: 20px; font-weight: 600;">
                <i class="fas fa-dice-five"></i> 五码五肖
            </span>
            <div style="margin-top: 8px; color: var(--theme-text-muted, #94a3b8); font-size: 0.9rem;">
                澳门${period ? ` · 第${period}期` : ''}
            </div>
        </div>
    `;

    const leftColumn = `
        <div style="${FIVE_ZODIAC_COLUMN_STYLE}">
            <div style="${FIVE_ZODIAC_COLUMN_TITLE_STYLE}">本期五码五肖</div>
            <div style="margin-top: 10px;">
                ${fiveZodiacPicksHtml(numbers, zodiacs, currentHitNumber, currentHitZodiac)}
            </div>
        </div>
    `;

    let rightColumn = '';
    if (currentHit) {
        rightColumn = `
            <div style="${FIVE_ZODIAC_COLUMN_STYLE}">
                <div style="${FIVE_ZODIAC_COLUMN_TITLE_STYLE}">本期开奖结果</div>
                <div style="${FIVE_ZODIAC_COLUMN_META_STYLE}">${fiveZodiacResultPillHtml(currentHit)}</div>
                <div style="margin-top: 12px;">${fiveZodiacDrawResultHtml(currentHit)}</div>
            </div>
        `;
    } else if (hit) {
        const hitNumbers = Array.isArray(hit.numbers) ? hit.numbers : [];
        const hitZodiacs = Array.isArray(hit.zodiacs) ? hit.zodiacs : [];
        const hitNumber = String(hit.special_number || '').trim();
        const hitZodiac = String(hit.special_zodiac || '').trim();

        rightColumn = `
            <div style="${FIVE_ZODIAC_COLUMN_STYLE}">
                <div style="${FIVE_ZODIAC_COLUMN_TITLE_STYLE}">最近一期命中</div>
                <div style="${FIVE_ZODIAC_COLUMN_META_STYLE}">
                    <span style="color: var(--theme-text-muted, #94a3b8); font-size: 0.8rem;">第${hit.period}期</span>
                    ${fiveZodiacResultPillHtml(hit)}
                </div>
                <div style="margin-top: 10px;">
                    ${fiveZodiacPicksHtml(hitNumbers, hitZodiacs, hitNumber, hitZodiac)}
                    <div style="margin-top: 10px;">${fiveZodiacDrawResultHtml(hit)}</div>
                </div>
            </div>
        `;
    }

    if (rightColumn) {
        html += `<div style="${FIVE_ZODIAC_ROW_STYLE}">${leftColumn}${rightColumn}</div>`;
    } else {
        html += `<div style="${FIVE_ZODIAC_ROW_STYLE}">${leftColumn}</div>`;
        html += `
            <div style="margin-top: 12px; text-align: center; color: var(--theme-gold-text, #fde68a); font-size: 0.85rem;">
                最近一期采集尚未开奖，暂无命中结果。
            </div>
        `;
    }

    html += `
        <div style="margin-top: 14px; text-align: center; color: var(--theme-text-muted, #94a3b8); font-size: 0.85rem;">
            数据来自澳门采集源，仅供参考。
        </div>
    `;

    predictionContent.innerHTML = html;
}

// 获取球的颜色类
function getBallColorClass(number) {
    const num = parseInt(number);
    
    // 红波
    const redBalls = [1, 2, 7, 8, 12, 13, 18, 19, 23, 24, 29, 30, 34, 35, 40, 45, 46];
    if (redBalls.includes(num)) return 'red';
    
    // 蓝波
    const blueBalls = [3, 4, 9, 10, 14, 15, 20, 25, 26, 31, 36, 37, 41, 42, 47, 48];
    if (blueBalls.includes(num)) return 'blue';
    
    // 绿波
    const greenBalls = [5, 6, 11, 16, 17, 21, 22, 27, 28, 32, 33, 38, 39, 43, 44, 49];
    if (greenBalls.includes(num)) return 'green';
    
    return '';
}

// 在页面加载完成后，为地区按钮添加切换事件监听器
document.addEventListener('DOMContentLoaded', function() {
    // 查找所有地区按钮
    const regionButtons = document.querySelectorAll('.region-btn');
    
    // 为每个地区按钮添加点击事件监听器
    regionButtons.forEach(button => {
        button.addEventListener('click', function() {
            // 清除预测结果
            clearPredictionResult();
            // 五码五肖只在澳门地区显示
            updateMacauFiveZodiacVisibility();
        });
    });

    updateMacauFiveZodiacVisibility();
});


