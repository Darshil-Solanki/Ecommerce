let update_btns = document.getElementsByClassName("update-cart");

for (i = 0; i < update_btns.length; i++) {
    update_btns[i].addEventListener("click", function() {
        let product_id = this.dataset.product;
        let action = this.dataset.action;

        if (user == "AnonymousUser") {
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
            return response.json();
        })
        .then((data) => {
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

    if (action == "remove") {
        cart[product_id]["quantity"] -= 1;

        if (cart[product_id]["quantity"] <= 0) {
            delete cart[product_id];
        }
    }
    document.cookie = "cart=" + JSON.stringify(cart) + ";domain=;path=/";

    location.reload();
}
