def get_customer_support_widget_html() -> str:
    return r"""<!DOCTYPE html>
<html lang="mr">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Retail-OS | 24/7 AI Customer Support & Returns Bot</title>
    <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=Noto+Sans+Devanagari:wght@400;500;600;700&display=swap" rel="stylesheet">
    <style>
        *, *::before, *::after { box-sizing: border-box; }
        html, body { margin: 0; padding: 0; height: 100%; }
        body {
            font-family: 'Noto Sans Devanagari', 'Inter', system-ui, -apple-system, sans-serif;
            background: radial-gradient(circle at top, #132043 0%, #070c1b 100%);
            color: #e2e8f0;
            display: flex;
            align-items: center;
            justify-content: center;
            padding: 16px;
        }
        .widget-shell {
            width: 100%;
            max-width: 720px;
            height: 90vh;
            max-height: 820px;
            background: #0f172a;
            border: 1px solid #1e293b;
            border-radius: 20px;
            box-shadow: 0 24px 64px rgba(0, 0, 0, 0.6);
            display: flex;
            flex-direction: column;
            overflow: hidden;
        }
        .widget-header {
            background: linear-gradient(90deg, #0f172a 0%, #1e1b4b 55%, #0f172a 100%);
            border-bottom: 1px solid #1e293b;
            padding: 14px 18px;
            display: flex;
            align-items: center;
            justify-content: space-between;
            gap: 12px;
        }
        .brand {
            display: flex;
            align-items: center;
            gap: 12px;
            min-width: 0;
            flex: 1;
        }
        .avatar-wrap { position: relative; flex-shrink: 0; }
        .avatar-box {
            width: 40px; height: 40px; border-radius: 12px;
            background: rgba(16, 185, 129, 0.16);
            border: 1px solid rgba(16, 185, 129, 0.35);
            display: flex; align-items: center; justify-content: center;
            font-size: 20px;
        }
        .status-dot {
            position: absolute; bottom: -2px; right: -2px;
            width: 10px; height: 10px; border-radius: 999px;
            background: #10b981; border: 2px solid #0f172a;
        }
        .brand-meta { min-width: 0; }
        .title-row {
            display: flex;
            align-items: center;
            gap: 8px;
            flex-wrap: wrap;
        }
        .title-row h1 {
            margin: 0;
            font-size: 15px;
            font-weight: 700;
            color: #ffffff;
            white-space: nowrap;
        }
        .badge {
            font-size: 10.5px;
            padding: 2px 8px;
            border-radius: 999px;
            font-weight: 600;
            white-space: nowrap;
        }
        .badge-green {
            background: rgba(16, 185, 129, 0.18);
            color: #6ee7b7;
            border: 1px solid rgba(16, 185, 129, 0.35);
        }
        .badge-indigo {
            background: rgba(99, 102, 241, 0.22);
            color: #c7d2fe;
            border: 1px solid rgba(99, 102, 241, 0.4);
        }
        .subtitle {
            margin: 3px 0 0;
            font-size: 11.5px;
            color: #94a3b8;
            white-space: nowrap;
            overflow: hidden;
            text-overflow: ellipsis;
        }
        .header-controls {
            display: flex;
            align-items: center;
            gap: 8px;
            flex-shrink: 0;
        }
        .ctrl-select, .ctrl-btn {
            background: #1e293b;
            color: #e2e8f0;
            border: 1px solid #334155;
            border-radius: 9px;
            padding: 6px 10px;
            font-size: 12px;
            cursor: pointer;
            font-family: inherit;
            outline: none;
            transition: border-color 0.15s, color 0.15s;
        }
        .ctrl-select:hover, .ctrl-btn:hover { border-color: #10b981; color: #ffffff; }
        .ctrl-btn.active { border-color: #10b981; color: #6ee7b7; }
        .quick-bar {
            background: rgba(2, 6, 23, 0.72);
            border-bottom: 1px solid #1e293b;
            padding: 10px 14px;
            display: flex;
            align-items: center;
            gap: 8px;
            overflow-x: auto;
            scrollbar-width: none;
        }
        .quick-bar::-webkit-scrollbar { display: none; }
        .pill-btn {
            white-space: nowrap;
            flex-shrink: 0;
            padding: 6px 12px;
            border-radius: 999px;
            background: #1e293b;
            border: 1px solid #334155;
            color: #e2e8f0;
            font-size: 12px;
            cursor: pointer;
            font-family: inherit;
            transition: background 0.15s, border-color 0.15s, color 0.15s;
        }
        .pill-btn:hover { background: #334155; border-color: #10b981; color: #ffffff; }
        #chatBox {
            flex: 1;
            padding: 18px;
            overflow-y: auto;
            display: flex;
            flex-direction: column;
            gap: 14px;
        }
        #chatBox::-webkit-scrollbar { width: 6px; }
        #chatBox::-webkit-scrollbar-track { background: #0f172a; }
        #chatBox::-webkit-scrollbar-thumb { background: #334155; border-radius: 4px; }
        .msg-row-bot { display: flex; align-items: flex-start; gap: 10px; }
        .msg-row-user { display: flex; justify-content: flex-end; }
        .bot-icon {
            width: 32px; height: 32px; border-radius: 10px;
            background: rgba(16, 185, 129, 0.18); color: #34d399;
            display: flex; align-items: center; justify-content: center;
            font-size: 15px; flex-shrink: 0;
        }
        .chat-bubble-bot {
            background: #1e293b;
            border-left: 3px solid #10b981;
            border-radius: 4px 16px 16px 16px;
            padding: 13px 16px;
            max-width: 82%;
            font-size: 13.5px;
            line-height: 1.6;
            color: #e2e8f0;
            word-break: break-word;
            box-shadow: 0 4px 14px rgba(0, 0, 0, 0.22);
        }
        .chat-bubble-user {
            background: #0284c7;
            border-radius: 16px 4px 16px 16px;
            padding: 11px 15px;
            max-width: 78%;
            font-size: 13.5px;
            line-height: 1.5;
            color: #ffffff;
            word-break: break-word;
            box-shadow: 0 4px 14px rgba(2, 132, 199, 0.25);
        }
        .chat-bubble-bot code {
            background: #0f172a; color: #fcd34d;
            padding: 1px 6px; border-radius: 5px;
            font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px;
        }
        .chat-bubble-bot a { color: #34d399; text-decoration: underline; font-weight: 600; }
        .chat-bubble-bot a:hover { color: #6ee7b7; }
        .suggested-wrap {
            margin-top: 10px;
            padding-top: 9px;
            border-top: 1px solid rgba(51, 65, 85, 0.8);
            display: flex;
            flex-wrap: wrap;
            gap: 6px;
        }
        .suggested-btn {
            font-size: 11.5px;
            padding: 5px 10px;
            border-radius: 8px;
            background: #334155;
            color: #e2e8f0;
            border: 1px solid #475569;
            cursor: pointer;
            font-family: inherit;
            transition: background 0.15s;
        }
        .suggested-btn:hover { background: #475569; color: #ffffff; }
        .typing-bar {
            padding: 6px 18px 10px;
            font-size: 12px;
            color: #94a3b8;
            display: flex;
            align-items: center;
            gap: 6px;
        }
        .hidden { display: none !important; }
        .widget-footer {
            padding: 12px 14px;
            background: #020617;
            border-top: 1px solid #1e293b;
        }
        .chat-form {
            display: flex;
            align-items: center;
            gap: 10px;
        }
        .input-msg {
            flex: 1;
            min-width: 0;
            background: #0f172a;
            border: 1px solid #334155;
            border-radius: 12px;
            padding: 12px 15px;
            color: #f1f5f9;
            font-size: 13.5px;
            outline: none;
            font-family: inherit;
            transition: border-color 0.15s;
        }
        .input-msg:focus { border-color: #10b981; }
        .send-btn {
            background: #059669;
            color: #ffffff;
            border: none;
            border-radius: 12px;
            padding: 12px 18px;
            font-size: 13.5px;
            font-weight: 600;
            cursor: pointer;
            display: flex;
            align-items: center;
            gap: 6px;
            flex-shrink: 0;
            font-family: inherit;
            transition: background 0.15s;
        }
        .send-btn:hover { background: #10b981; }
        .send-btn:disabled { opacity: 0.6; cursor: not-allowed; }
        @media (max-width: 560px) {
            body { padding: 0; }
            .widget-shell { height: 100vh; max-height: none; border-radius: 0; border: none; }
            .widget-header { padding: 12px 14px; }
            .subtitle { display: none; }
            .chat-bubble-bot, .chat-bubble-user { max-width: 90%; }
        }
    </style>
</head>
<body>
    <div class="widget-shell">
        <header class="widget-header">
            <div class="brand">
                <div class="avatar-wrap">
                    <div class="avatar-box">🤖</div>
                    <span class="status-dot"></span>
                </div>
                <div class="brand-meta">
                    <div class="title-row">
                        <h1>Retail-OS AI Customer Care</h1>
                        <span class="badge badge-green">24/7 Active</span>
                        <span id="storeBadge" class="badge badge-indigo hidden">📍 <span id="storeBadgeName"></span></span>
                    </div>
                    <p class="subtitle">ऑर्डर ट्रॅकिंग • बिल डाऊनलोड • रिटर्न व स्टोअर सहाय्य</p>
                </div>
            </div>

            <div class="header-controls">
                <select id="langSelector" class="ctrl-select" title="Language">
                    <option value="mr">मराठी</option>
                    <option value="hi">हिंदी</option>
                    <option value="en">EN</option>
                </select>
                <button id="voiceToggleBtn" type="button" class="ctrl-btn active">
                    🔊 <span id="voiceStatus">ON</span>
                </button>
            </div>
        </header>

        <div class="quick-bar" id="quickBar">
            <button type="button" class="pill-btn" data-query="माझी ऑर्डर कुठे आहे?">📦 ऑर्डर ट्रॅक करा</button>
            <button type="button" class="pill-btn" data-query="मला टॅक्स इनव्हॉइस बिल डाऊनलोड करायचे आहे">🧾 बिल डाऊनलोड</button>
            <button type="button" class="pill-btn" data-query="वस्तू रिटर्न किंवा बदलून हवी आहे">🔄 रिटर्न विनंती</button>
            <button type="button" class="pill-btn" data-query="रिटर्न स्थिती तपासा">📋 रिटर्न स्थिती</button>
            <button type="button" class="pill-btn" data-query="दुकान कधी उघडे असते आणि पत्ता काय?">🏪 दुकान पत्ता व वेळ</button>
            <button type="button" class="pill-btn" data-query="होम डिलिव्हरी कधी आणि कशी मिळते?">🛵 डिलिव्हरी</button>
            <button type="button" class="pill-btn" data-query="पेमेंटचे कोणते पर्याय उपलब्ध आहेत?">💳 पेमेंट पर्याय</button>
            <button type="button" class="pill-btn" data-query="आजच्या चालू ऑफर्स आणि डिस्काउंट्स सांगा">🎁 ऑफर्स</button>
            <button type="button" class="pill-btn" data-query="थेट स्टोअर मॅनेजरशी संपर्क कसा करायचा?">📞 मॅनेजर संपर्क</button>
        </div>

        <main id="chatBox">
            <div class="msg-row-bot">
                <div class="bot-icon">🤖</div>
                <div class="chat-bubble-bot">
                    <p style="font-weight:700;color:#34d399;margin:0 0 6px;">सस्नेह नमस्कार! 🙏</p>
                    <p style="margin:0 0 8px;">मी आपला २४/७ AI ग्राहक सेवा प्रतिनिधी आहे. मी थेट तुमच्या स्टोअर डेटाबेसशी जोडलेला आहे:</p>
                    <ul style="margin:0 0 8px;padding-left:18px;font-size:12.5px;color:#cbd5e1;">
                        <li><strong>ऑर्डर ट्रॅकिंग:</strong> मोबाईल नंबर किंवा ऑर्डर नंबर टाईप करून डिलिव्हरी स्थिती पाहा.</li>
                        <li><strong>बिल डाऊनलोड:</strong> अधिकृत Tax Invoice PDF डाऊनलोड लिंक मिळवा.</li>
                        <li><strong>रिटर्न व एक्सचेंज:</strong> तुमच्या स्टोअरच्या पॉलिसीनुसार रिटर्न नोंदवा व स्थिती पाहा.</li>
                        <li><strong>स्टोअर माहिती व स्टॉक:</strong> तुमच्या स्टोअरचा पत्ता, तास, मॅनेजर संपर्क, ऑफर्स आणि वस्तूंचा स्टॉक.</li>
                    </ul>
                    <p style="margin:0;font-size:12px;color:#94a3b8;">खाली तुमचा प्रश्न, ऑर्डर क्र. किंवा नोंदणीकृत १०-अंकी मोबाईल नंबर टाईप करा!</p>
                </div>
            </div>
        </main>

        <div id="typingIndicator" class="typing-bar hidden">
            <span>⏳ उत्तर शोधत आहे...</span>
        </div>

        <footer class="widget-footer">
            <form id="chatForm" class="chat-form">
                <input
                    type="text"
                    id="messageInput"
                    placeholder="प्रश्न, ऑर्डर क्रमांक किंवा १०-अंकी मोबाईल नंबर टाका..."
                    autocomplete="off"
                    class="input-msg"
                />
                <button type="submit" id="sendBtn" class="send-btn">
                    <span>पाठवा</span>
                    <span>➤</span>
                </button>
            </form>
        </footer>
    </div>

    <script>
        const chatBox = document.getElementById('chatBox');
        const chatForm = document.getElementById('chatForm');
        const messageInput = document.getElementById('messageInput');
        const sendBtn = document.getElementById('sendBtn');
        const langSelector = document.getElementById('langSelector');
        const typingIndicator = document.getElementById('typingIndicator');
        const voiceToggleBtn = document.getElementById('voiceToggleBtn');
        const voiceStatus = document.getElementById('voiceStatus');

        let isVoiceEnabled = true;

        const urlParams = new URLSearchParams(window.location.search);
        const prePhone = urlParams.get('phone') || null;
        const fixedStoreId = urlParams.get('store_id');
        const fixedTenantId = urlParams.get('tenant_id');
        let activeStoreName = sessionStorage.getItem('retailos_store_name') || '';
        let sessionId = sessionStorage.getItem('retailos_support_session_id') || '';
        let activeLang = urlParams.get('lang') || sessionStorage.getItem('retailos_support_lang') || 'mr';

        const PLACEHOLDERS = {
            mr: 'प्रश्न, ऑर्डर क्रमांक किंवा १०-अंकी मोबाईल नंबर टाका...',
            hi: 'अपना प्रश्न, ऑर्डर नंबर या 10-अंकीय मोबाइल नंबर लिखें...',
            en: 'Type your question, order number, or 10-digit mobile number...'
        };
        const SEND_LABELS = { mr: 'पाठवा', hi: 'भेजें', en: 'Send' };

        if (['mr', 'hi', 'en'].includes(activeLang)) {
            langSelector.value = activeLang;
        }
        messageInput.placeholder = PLACEHOLDERS[activeLang] || PLACEHOLDERS.mr;
        sendBtn.querySelector('span').textContent = SEND_LABELS[activeLang] || SEND_LABELS.mr;

        function updateStoreBadge(name) {
            const badge = document.getElementById('storeBadge');
            const badgeName = document.getElementById('storeBadgeName');
            if (!badge || !badgeName) return;
            if (name) {
                badgeName.textContent = name;
                badge.classList.remove('hidden');
            } else {
                badge.classList.add('hidden');
            }
        }

        if (activeStoreName) {
            updateStoreBadge(activeStoreName);
        }

        langSelector.addEventListener('change', () => {
            activeLang = langSelector.value;
            sessionStorage.setItem('retailos_support_lang', activeLang);
            messageInput.placeholder = PLACEHOLDERS[activeLang] || PLACEHOLDERS.mr;
            sendBtn.querySelector('span').textContent = SEND_LABELS[activeLang] || SEND_LABELS.mr;
        });

        voiceToggleBtn.addEventListener('click', () => {
            isVoiceEnabled = !isVoiceEnabled;
            voiceStatus.textContent = isVoiceEnabled ? 'ON' : 'OFF';
            voiceToggleBtn.classList.toggle('active', isVoiceEnabled);
            if (!isVoiceEnabled && 'speechSynthesis' in window) {
                window.speechSynthesis.cancel();
            }
        });

        document.querySelectorAll('#quickBar .pill-btn').forEach((btn) => {
            btn.addEventListener('click', () => {
                const q = btn.dataset.query || '';
                handleSend(q);
            });
        });

        function escapeHtml(text) {
            const div = document.createElement('div');
            div.textContent = String(text ?? '');
            return div.innerHTML;
        }

        function sanitizeUrl(rawUrl) {
            const trimmed = String(rawUrl || '').trim();
            if (trimmed.startsWith('/') || trimmed.startsWith('https://') || trimmed.startsWith('http://')) {
                return trimmed.replace(/"/g, '&quot;');
            }
            return '#';
        }

        function formatMarkdown(text) {
            let safe = escapeHtml(text);
            safe = safe
                .replace(/\*\*(.*?)\*\*/g, '<strong>$1</strong>')
                .replace(/\*(.*?)\*/g, '<em>$1</em>')
                .replace(/`([^`]+)`/g, '<code>$1</code>')
                .replace(/\[([^\]]+)\]\(([^)]+)\)/g, (_, label, url) => {
                    const cleanHref = sanitizeUrl(url);
                    return `<a href="${cleanHref}" target="_blank" rel="noopener noreferrer">${label} ↗</a>`;
                })
                .replace(/\n/g, '<br/>');
            return safe;
        }

        function scrollToBottom() {
            requestAnimationFrame(() => {
                chatBox.scrollTop = chatBox.scrollHeight;
            });
        }

        function appendUserMessage(text) {
            const wrap = document.createElement('div');
            wrap.className = 'msg-row-user';
            const bubble = document.createElement('div');
            bubble.className = 'chat-bubble-user';
            bubble.textContent = text;
            wrap.appendChild(bubble);
            chatBox.appendChild(wrap);
            scrollToBottom();
        }

        function appendBotMessage(data) {
            const wrap = document.createElement('div');
            wrap.className = 'msg-row-bot';

            const icon = document.createElement('div');
            icon.className = 'bot-icon';
            icon.textContent = '🤖';

            const bubble = document.createElement('div');
            bubble.className = 'chat-bubble-bot';

            const bodyDiv = document.createElement('div');
            bodyDiv.innerHTML = formatMarkdown(data.reply || '');
            bubble.appendChild(bodyDiv);

            if (Array.isArray(data.suggested_actions) && data.suggested_actions.length > 0) {
                const actionsWrap = document.createElement('div');
                actionsWrap.className = 'suggested-wrap';
                data.suggested_actions.forEach((act) => {
                    const btn = document.createElement('button');
                    btn.type = 'button';
                    btn.className = 'suggested-btn';
                    btn.textContent = `👉 ${act}`;
                    btn.addEventListener('click', () => handleSend(act));
                    actionsWrap.appendChild(btn);
                });
                bubble.appendChild(actionsWrap);
            }

            wrap.appendChild(icon);
            wrap.appendChild(bubble);
            chatBox.appendChild(wrap);
            scrollToBottom();

            if (isVoiceEnabled && (data.speech_text || data.reply)) {
                speakAloud(data.speech_text || data.reply);
            }
        }

        async function handleSend(text) {
            if (!text || !text.trim()) return;
            const query = text.trim();

            appendUserMessage(query);
            typingIndicator.classList.remove('hidden');
            sendBtn.disabled = true;
            scrollToBottom();

            try {
                const res = await fetch('/api/v1/support/chat', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        query: query,
                        customer_phone: prePhone,
                        session_id: sessionId || null,
                        store_id: fixedStoreId ? parseInt(fixedStoreId, 10) : null,
                        tenant_id: fixedTenantId ? parseInt(fixedTenantId, 10) : null,
                        language: activeLang || 'mr'
                    })
                });

                const data = await res.json();
                typingIndicator.classList.add('hidden');
                sendBtn.disabled = false;

                if (!res.ok) {
                    const errText = data.message || (data.detail && data.detail.message) || 'विनंती तपासताना त्रुटी आली.';
                    appendBotMessage({
                        reply: `⚠️ ${errText}`,
                        suggested_actions: ['दुकान वेळ व पत्ता', 'मॅनेजरशी बोला']
                    });
                    return;
                }

                if (data.session_id) {
                    sessionId = data.session_id;
                    sessionStorage.setItem('retailos_support_session_id', sessionId);
                }

                const resolvedStoreName = data.store_name || (data.data && data.data.store_name);
                if (resolvedStoreName) {
                    activeStoreName = resolvedStoreName;
                    sessionStorage.setItem('retailos_store_name', activeStoreName);
                    updateStoreBadge(activeStoreName);
                }

                appendBotMessage(data);
            } catch (err) {
                typingIndicator.classList.add('hidden');
                sendBtn.disabled = false;
                appendBotMessage({
                    reply: '⚠️ सर्व्हरशी संपर्क करताना अडचण आली. कृपया पुन्हा प्रयत्न करा किंवा थेट दुकानाशी संपर्क साधा.',
                    suggested_actions: ['दुकान वेळ व पत्ता', 'मॅनेजरशी बोला']
                });
            }
        }

        chatForm.addEventListener('submit', (e) => {
            e.preventDefault();
            const val = messageInput.value;
            messageInput.value = '';
            handleSend(val);
        });

        function speakAloud(text) {
            if (!('speechSynthesis' in window)) return;
            window.speechSynthesis.cancel();
            const cleanText = String(text)
                .replace(/[*_#`\[\]()]/g, ' ')
                .replace(/https?:\/\/\S+/g, ' ');
            const utterance = new SpeechSynthesisUtterance(cleanText);
            const voices = window.speechSynthesis.getVoices();
            const prefix = activeLang === 'en' ? 'en' : (activeLang === 'hi' ? 'hi' : 'mr');
            const matchedVoice = voices.find((v) => v.lang.toLowerCase().startsWith(prefix))
                || voices.find((v) => v.lang.startsWith('mr') || v.lang.startsWith('hi'));
            if (matchedVoice) utterance.voice = matchedVoice;
            utterance.rate = 1.0;
            window.speechSynthesis.speak(utterance);
        }
    </script>
</body>
</html>
"""
