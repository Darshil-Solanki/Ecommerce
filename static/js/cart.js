// Shows an error in the page (the #page-message area in base.html) instead of a pop-up.
function show_message(text) {
    const box = document.getElementById("page-message");
    if (!box) { return; }
    const alert_box = document.createElement("div");
    alert_box.className = "alert alert-danger";
    alert_box.setAttribute("role", "alert");
    alert_box.textContent = text;  // textContent: server text is never parsed as HTML
    box.replaceChildren(alert_box);
    box.scrollIntoView({ block: "nearest" });
}

let update_btns = document.getElementsByClassName("update-cart");

for (let i = 0; i < update_btns.length; i++) {
    update_btns[i].addEventListener("click", function() {
        let product_id = this.dataset.product;
        let action = this.dataset.action;

        if (!is_authenticated) {
            add_cookie_item(product_id, action);
        } else {
            update_user_order(product_id, action);
        }
    });
}

function update_user_order(product_id, action) {
    let url = "/update_item/";

    fetch(url, {
        method: "POST",
        headers: {
            "Content-Type": "application/json",
            "X-CSRFToken": csrftoken,
        },
        body: JSON.stringify({ product_id: product_id, action: action }),
    })
        .then((response) => {
            return response.json().then((data) => ({ ok: response.ok, data: data }));
        })
        .then(({ ok, data }) => {
            if (!ok) {
                // Stay on the page so the message is not wiped by a reload.
                show_message(data.error || "Could not update the cart.");
                return;
            }
            location.reload();
        });
}

function add_cookie_item(product_id, action) {

    if (action == "add") {
        if (cart[product_id] == undefined) {
            cart[product_id] = { quantity: 1 };
        } else {
            cart[product_id]["quantity"] += 1;
        }
    }

    if (action == "remove" && cart[product_id] != undefined) {
        cart[product_id]["quantity"] -= 1;

        if (cart[product_id]["quantity"] <= 0) {
            delete cart[product_id];
        }
    }
    // Lax keeps the cookie off cross-site requests; 30 days keeps a guest's cart between visits.
    document.cookie = "cart=" + JSON.stringify(cart) + ";path=/;max-age=2592000;SameSite=Lax";

    location.reload();
}
